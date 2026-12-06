"""
Cache utilities for user-scoped Valkey caching.

Provides helper functions for building per-user cache keys and
invalidating related caches on mutation operations.
All cache operations are fault-tolerant — failures log warnings
and fall through to the database, never crash the request.
"""

import json
import logging

from redis.exceptions import AuthenticationError

from extensions import cache
from utils.log_sanitizer import sanitize_log_value
from utils.valkey_auth import ensure_fresh_token, refresh_after_auth_failure

logger = logging.getLogger(__name__)

# TTLs in seconds
TTL_SHORT = 300  # 5 minutes — recipe stats, collections list
TTL_MEDIUM = 600  # 10 minutes — individual recipes, collections
TTL_IMAGE = 86400  # 24 hours — recipe images (rarely change)

# Bump whenever the rendered Pinterest image changes independently of its
# source bytes. This versions both the Valkey key and the public URL so neither
# internal nor HTTP caches can serve an older transformation.
PIN_VARIANT_VERSION = 2

# Ceiling for cached JSON response payloads. Recipe rows written before the
# GCS migration can still carry a base64 image under data["ai_image_data"]
# (generation_api_bp still reads that fallback), so an unguarded set would put
# multi-MB blobs in Valkey once per owner. Oversized payloads are simply not
# cached — a miss returns exactly what a hit would have, so skipping is
# always safe. Image bytes are cached through safe_set without this guard,
# since being large is the whole point there.
MAX_JSON_CACHE_BYTES = 256 * 1024


# ── Safe cache operations (never raise) ───────────────────────────────────────


def _call_with_auth_retry(op):
    """Run a cache operation; on an IAM auth rejection, refresh and retry ONCE.

    The Memorystore IAM token can expire before the background refresh fires
    (KAN-268). Instead of failing every command until then, refresh the token
    on the first AuthenticationError and retry exactly once. Any error on the
    retry — or a refresh that did not happen — propagates to the caller's
    existing fault-tolerant handler. Never loops.

    Before the op, ``ensure_fresh_token`` refreshes a token that is inside its
    expiry margin on this request's CPU (KAN-318); it is a no-op otherwise and
    never raises.
    """
    ensure_fresh_token()
    try:
        return op()
    except AuthenticationError:
        if not refresh_after_auth_failure():
            raise
    return op()


def safe_get(key):
    """Get from cache. Returns None on any failure."""
    try:
        return _call_with_auth_retry(lambda: cache.get(key))
    except Exception as e:
        logger.warning(
            "Cache GET failed for %s: %s",
            sanitize_log_value(key),
            sanitize_log_value(e),
        )
        return None


def safe_set(key, value, timeout=None, max_bytes=None):
    """Set in cache. Silently ignores failures.

    When ``max_bytes`` is given, a payload whose JSON encoding exceeds it is
    skipped rather than stored. Skipping is not a correctness concern: the
    handler returns the freshly built response either way.
    """
    try:
        if max_bytes is not None:
            try:
                size = len(json.dumps(value, default=str).encode("utf-8"))
            except (TypeError, ValueError):
                # Not JSON-encodable — do not guess at its size, just skip.
                return
            if size > max_bytes:
                logger.info(
                    "Cache SET skipped for %s: payload %d bytes exceeds %d",
                    sanitize_log_value(key),
                    size,
                    max_bytes,
                )
                return
        _call_with_auth_retry(lambda: cache.set(key, value, timeout=timeout))
    except Exception as e:
        logger.warning(
            "Cache SET failed for %s: %s",
            sanitize_log_value(key),
            sanitize_log_value(e),
        )


# ── Key builders ──────────────────────────────────────────────────────────────


def safe_add(key, value, timeout=None):
    """Set ``key`` only if it is absent. True when this call set it; False on any failure.

    On Redis/Valkey this is one ``SET NX EX`` command. Cachelib's own ``add``
    sends SETNX and then EXPIRE: if the second fails, the key stays forever.
    """

    def add():
        backend = cache.cache
        client = getattr(backend, "_write_client", None)
        if client is None or not timeout:
            return cache.add(key, value, timeout=timeout)
        return client.set(
            f"{backend._get_prefix()}{key}",
            backend.serializer.dumps(value),
            nx=True,
            ex=int(timeout),
        )

    try:
        return bool(_call_with_auth_retry(add))
    except Exception as e:
        logger.warning(
            "Cache ADD failed for %s: %s",
            sanitize_log_value(key),
            sanitize_log_value(e),
        )
        return False


def safe_compare_delete(key, expected_value):
    """Delete ``key`` only when it still contains ``expected_value``.

    Redis/Valkey executes the comparison and deletion in one Lua command so a
    lease that expires and is reacquired cannot be deleted by its former
    owner. Simpler local cache backends use the equivalent best-effort pair of
    operations because they do not expose a scripting client.
    """

    def compare_delete():
        backend = cache.cache
        client = getattr(backend, "_write_client", None)
        if client is None:
            if cache.get(key) != expected_value:
                return False
            return bool(cache.delete(key))
        script = """
            if redis.call('get', KEYS[1]) == ARGV[1] then
                return redis.call('del', KEYS[1])
            end
            return 0
        """
        return bool(
            client.eval(
                script,
                1,
                f"{backend._get_prefix()}{key}",
                backend.serializer.dumps(expected_value),
            )
        )

    try:
        return bool(_call_with_auth_retry(compare_delete))
    except Exception as e:
        logger.warning(
            "Cache compare-and-delete failed for %s: %s",
            sanitize_log_value(key),
            sanitize_log_value(e),
        )
        return False


def safe_delete(key):
    """Delete from cache. Silently ignores failures."""
    try:
        _call_with_auth_retry(lambda: cache.delete(key))
    except Exception as e:
        logger.warning(
            "Cache DELETE failed for %s: %s",
            sanitize_log_value(key),
            sanitize_log_value(e),
        )


def _owner_prefix(user_id, guest_session_id):
    """Build a cache key prefix scoped to the current user or guest."""
    if user_id is not None:
        return f"u:{user_id}"
    return f"g:{guest_session_id}"


def recipe_key(user_id, guest_session_id, recipe_id):
    return f"vgc:{_owner_prefix(user_id, guest_session_id)}:r:{recipe_id}"


def recipe_stats_key(user_id, guest_session_id):
    return f"vgc:{_owner_prefix(user_id, guest_session_id)}:rstats"


def collections_list_key(user_id, guest_session_id):
    return f"vgc:{_owner_prefix(user_id, guest_session_id)}:colls"


def collection_key(user_id, guest_session_id, collection_id):
    return f"vgc:{_owner_prefix(user_id, guest_session_id)}:c:{collection_id}"


def recipe_image_key(recipe_id, version=None):
    """Full-size image bytes. NOT user-scoped — same image for everyone.

    Keyed on the image's version (KAN-283), like the sized variants below: a
    PUT that replaces the stored image changes the version, so the next read
    misses instead of serving the old bytes under the page's new ``?v=`` URL.
    ``version=None`` names the pre-KAN-283 unversioned key, which only
    ``invalidate_recipe_image`` still touches.
    """
    if version is None:
        return f"vgc:img:{recipe_id}"
    return f"vgc:img:{recipe_id}:{version}"


def recipe_image_variant_key(recipe_id, width, version):
    """A sized WebP variant (KAN-271), keyed on the image's version.

    Versioned rather than invalidated: a regenerated image has a new version,
    so its variants are new keys and the old ones age out on their TTL.
    ``invalidate_recipe_image`` therefore does not need to enumerate widths.
    """
    return f"vgc:img:{recipe_id}:w{width}:{version}"


def recipe_image_pin_key(recipe_id, version):
    """The 2:3 Pinterest pin JPEG (KAN-284), versioned like the sized variants.

    ``pin2``: the pin shape changed (landscape photos are cropped to a square
    before padding), so pins cached under the old shape must not be served.
    """
    return f"vgc:img:{recipe_id}:pin{PIN_VARIANT_VERSION}:{version}"


# ── Invalidation helpers ──────────────────────────────────────────────────────


def recipe_step_image_key(recipe_id, version):
    """One step sketch's bytes (KAN-472). ``version`` names the bytes, so nothing invalidates it."""
    return f"vgc:img:{recipe_id}:step:{version}"


def recipe_step_images_building_key(recipe_id):
    return f"vgc:steps:building:{recipe_id}"


def recipe_step_images_queued_key(recipe_id, owed_hash):
    """Marks a sketch build as queued for this recipe and set of owed steps (KAN-472)."""
    return f"vgc:steps:queued:{recipe_id}:{owed_hash}"


def recipe_metadata_building_key(recipe_id, inputs_hash):
    return f"vgc:meta:building:{recipe_id}:{inputs_hash}"


def recipe_metadata_queued_key(recipe_id, inputs_hash):
    """Marks a metadata build as queued for this recipe and content version (KAN-388)."""
    return f"vgc:meta:queued:{recipe_id}:{inputs_hash}"


def invalidate_recipe(user_id, guest_session_id, recipe_id):
    """Invalidate caches after a recipe is created, updated, or deleted."""
    keys = [
        recipe_key(user_id, guest_session_id, recipe_id),
        recipe_stats_key(user_id, guest_session_id),
    ]
    _delete_keys(keys)


def invalidate_recipe_image(recipe_id):
    """Drop the unversioned full-size entry left by pre-KAN-283 deploys.

    Versioned entries need no invalidation: a regenerated or replaced image has
    a new version, so its reads use a new key and the old one ages out on TTL.
    """
    _delete_keys([recipe_image_key(recipe_id)])


def invalidate_collection(user_id, guest_session_id, collection_id=None):
    """Invalidate collection caches after mutation."""
    keys = [collections_list_key(user_id, guest_session_id)]
    if collection_id:
        keys.append(collection_key(user_id, guest_session_id, collection_id))
    _delete_keys(keys)


def invalidate_identity(user_id, guest_session_id, recipe_ids=(), collection_ids=()):
    """Invalidate every cache entry owned by one identity.

    Used by the guest-to-account merge, which reassigns recipe and cookbook
    rows between two owner scopes at once. Both the source (guest) and target
    (user) scopes must be cleared: the target gains rows it has already cached
    a stats/list answer for, and the source keys would otherwise survive until
    TTL against a session that no longer owns anything.

    Key builders are per-owner, and Valkey key scanning is deliberately avoided
    here (KEYS/SCAN across a shared instance is a foot-gun), so callers pass
    the specific ids they touched.
    """
    keys = [
        recipe_stats_key(user_id, guest_session_id),
        collections_list_key(user_id, guest_session_id),
    ]
    keys.extend(recipe_key(user_id, guest_session_id, rid) for rid in recipe_ids)
    keys.extend(collection_key(user_id, guest_session_id, cid) for cid in collection_ids)
    _delete_keys(keys)


def _delete_keys(keys):
    """Delete cache keys, logging failures without raising."""
    for key in keys:
        try:
            _call_with_auth_retry(lambda: cache.delete(key))
        except Exception as e:
            logger.warning(
                "Cache delete failed for %s: %s",
                sanitize_log_value(key),
                sanitize_log_value(e),
            )
            # A rejected credential affects the whole connection pool, not one
            # key. Stop this bulk invalidation after the first unrecoverable
            # auth error instead of emitting the same warning for every key.
            # Other failures remain key-local and continue best-effort.
            if isinstance(e, AuthenticationError):
                break
