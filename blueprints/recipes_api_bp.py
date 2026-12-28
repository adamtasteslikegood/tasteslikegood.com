"""
Recipe API Blueprint - RESTful endpoints for recipe management.

Provides database-backed recipe CRUD operations:
- GET /api/recipes - List user's recipes
- POST /api/recipes - Create new recipe
- GET /api/recipes/:id - Get specific recipe
- PUT /api/recipes/:id - Update recipe
- DELETE /api/recipes/:id - Delete recipe
"""

import logging

from flask import Blueprint, jsonify, request, session

from extensions import db
from models import RetiredSlug, User
from repositories import db_recipe_repository
from repositories.recipe_write_revision import WriteConflict, claim_write, prepare_write
from utils.cache_utils import (
    MAX_JSON_CACHE_BYTES,
    TTL_MEDIUM,
    TTL_SHORT,
    invalidate_recipe,
    recipe_key,
    recipe_stats_key,
    safe_get,
    safe_set,
)
from utils.log_sanitizer import sanitize_log_value
from utils.request_utils import json_object_body
from utils.session_utils import get_or_create_session_id

logger = logging.getLogger(__name__)

recipes_api_bp = Blueprint("recipes_api", __name__, url_prefix="/api/recipes")


def get_current_user_id():
    """
    Get the current authenticated user's ID from session.

    Returns:
        User ID (int) or None if not authenticated
    """
    return session.get("user_id")


def require_auth_or_guest(f):
    """
    Decorator that allows both authenticated and guest users.
    Sets user_id to None for guests.
    """

    def decorated_function(*args, **kwargs):
        user_id = get_current_user_id()
        guest_session_id = get_or_create_session_id()
        # Pass both scopes; route/repository chooses the correct one.
        return f(user_id=user_id, guest_session_id=guest_session_id, *args, **kwargs)

    decorated_function.__name__ = f.__name__
    return decorated_function


@recipes_api_bp.route("", methods=["GET"])
@require_auth_or_guest
def list_recipes(user_id, guest_session_id):
    """
    List all recipes for the current user.

    Returns:
        JSON array of recipes with metadata (id, name, created_at, etc.)
    """
    try:
        recipes = db_recipe_repository.get_user_recipes(user_id, guest_session_id)
        # KAN-291: rows owning a retired_slug marker (a migration owner marker on
        # a private slug, or a published row's rename alias). Deleting one makes
        # the slug permanent, so the SPA must warn even when first_published_at
        # is NULL.
        reserved = {
            recipe_id
            for (recipe_id,) in db.session.query(RetiredSlug.recipe_id)
            .filter(RetiredSlug.recipe_id.in_([recipe.id for recipe in recipes]))
            .distinct()
        }

        return (
            jsonify(
                {
                    "recipes": [
                        {
                            "id": recipe.id,
                            "name": recipe.name,
                            "data": recipe.data,
                            # Column values are authoritative over the blob's
                            # copies, which can lag on rows written before the
                            # blob-sync era — the SPA prefers these (KAN-139).
                            "slug": recipe.slug,
                            "is_public": recipe.is_public,
                            "is_canonical": recipe.is_canonical,
                            "source_slug": recipe.source_slug,
                            "source_recipe_id": recipe.source_recipe_id,
                            "origin": recipe.origin,
                            # KAN-459 / #3758: the only listed statuses are
                            # "ready" and "generating_image" (KAN-381 filters
                            # the rest out), so this says whether a row's photo
                            # is still being generated. Without it a client that
                            # reloaded mid-generation could not tell a recipe
                            # waiting on its image from one that simply has
                            # none, and showed "Image not available" until the
                            # next reload. There is no blob copy to disagree
                            # with: status is a column only.
                            "status": recipe.status,
                            "first_published_at": (
                                recipe.first_published_at.isoformat()
                                if recipe.first_published_at
                                else None
                            ),
                            "slug_reserved": recipe.id in reserved,
                            "created_at": (
                                recipe.created_at.isoformat() if recipe.created_at else None
                            ),
                            "updated_at": (
                                recipe.updated_at.isoformat() if recipe.updated_at else None
                            ),
                        }
                        for recipe in recipes
                    ],
                    "count": len(recipes),
                    "user_id": user_id,
                    "guest_session_id": guest_session_id,
                }
            ),
            200,
        )

    except Exception as e:
        logger.error(f"Error listing recipes: {e}")
        return jsonify({"error": "Failed to fetch recipes"}), 500


@recipes_api_bp.after_request
def discard_refused_write(response):
    if request.method in {"POST", "PUT", "DELETE"} and response.status_code >= 400:
        db.session.rollback()
    return response


@recipes_api_bp.route("/<recipe_id>/write-fence", methods=["POST"])
@require_auth_or_guest
def recipe_write_fence(user_id, guest_session_id, recipe_id):
    _, bad_body = json_object_body()
    if bad_body:
        return bad_body
    try:
        response = jsonify(prepare_write(recipe_id, user_id, guest_session_id))
        response.cache_control.no_store = True
        return response
    except WriteConflict as error:
        return jsonify({"error": "Invalid recipe identifier."}), error.status


def _claim(recipe_id, user_id, guest_session_id, guarded):
    restore = request.headers.get("X-Recipe-Restore")
    if restore is not None and (restore != "1" or request.method != "POST"):
        raise WriteConflict(400)
    claim_write(
        recipe_id,
        user_id,
        guest_session_id,
        guarded=guarded,
        revision=request.headers.get("X-Recipe-Revision"),
        delete=request.method == "DELETE",
        restore=restore is not None,
    )


def _write_conflict(error):
    return (
        jsonify({"error": "Refresh this recipe before writing.", "code": "RECIPE_REVISION"}),
        error.status,
    )


@recipes_api_bp.route("/<recipe_id>/write", methods=["POST"])
@recipes_api_bp.route("", methods=["POST"])
@require_auth_or_guest
def create_recipe(user_id, guest_session_id, recipe_id=None):
    """
    Create a new recipe.

    Request body:
        {
            "name": "Recipe Name",
            "ingredients": [...],
            "instructions": [...],
            ... (full recipe data)
        }

    Returns:
        Created recipe with ID
    """
    try:
        recipe_data, bad_body = json_object_body()
        if bad_body:
            return bad_body

        if not recipe_data:
            return jsonify({"error": "No recipe data provided"}), 400

        if "name" not in recipe_data:
            return jsonify({"error": "Recipe name is required"}), 400

        if recipe_id is not None and recipe_data.get("id") != recipe_id:
            return jsonify({"error": "Recipe identifier mismatch."}), 400
        if "id" in recipe_data:
            _claim(recipe_data["id"], user_id, guest_session_id, recipe_id is not None)
        recipe = db_recipe_repository.create_recipe(recipe_data, user_id, guest_session_id)

        if not recipe:
            return jsonify({"error": "Failed to create recipe"}), 500

        # A new row changes this owner's count, and the id may collide with a
        # tombstoned key from an earlier row of the same id.
        invalidate_recipe(user_id, guest_session_id, recipe.id)

        return jsonify(recipe.to_dict()), 201

    except WriteConflict as error:
        return _write_conflict(error)
    except db_recipe_repository.RecipeOwnershipError as e:
        # KAN-155: 409, not 500. The row exists and is owned by someone else —
        # a deliberate refusal, not an internal failure. Answering 500 here is
        # what made the UI tell the user to check their connection.
        #
        # `code` rides alongside the fixed message so the SPA can give the right
        # remedy: two of the three refusals are recoverable by the user (log in),
        # and the single prose string cannot say that without being wrong for the
        # third. e.code is a module constant, never user input or exception text
        # — the fixed-string rule (py/stack-trace-exposure) still holds.
        return (
            jsonify({"error": db_recipe_repository.RECIPE_OWNERSHIP_ERROR, "code": e.code}),
            409,
        )
    except db_recipe_repository.RecipeDuplicateError as e:
        # KAN-213: 409, not 500. The database refused a second save of the same
        # public recipe by the same owner — a deliberate refusal from the
        # partial unique index, not an internal failure. Sprint 6 R1 named
        # exactly this: a working constraint reported as 500 would tell the user
        # to check their connection when the real answer is "you already have
        # this". Same fixed-string + `code` contract as the ownership refusal.
        return (
            jsonify({"error": db_recipe_repository.RECIPE_DUPLICATE_ERROR, "code": e.code}),
            409,
        )
    except db_recipe_repository.RecipeSlugError:
        # Fixed message, not str(e): exception text must never reach clients.
        return jsonify({"error": db_recipe_repository.PUBLIC_SLUG_REQUIRED_ERROR}), 400
    except db_recipe_repository.CanonicalRecipeError:
        return jsonify({"error": db_recipe_repository.CANONICAL_RECIPE_LOCKED_ERROR}), 400
    except db_recipe_repository.ManualRecipeError:
        return jsonify({"error": db_recipe_repository.MANUAL_RECIPE_UNPUBLISHABLE_ERROR}), 400
    except db_recipe_repository.SavedCopyPublishError:
        return jsonify({"error": db_recipe_repository.SAVED_COPY_PUBLISH_ERROR}), 403
    except Exception as e:
        logger.error(f"Error creating recipe: {e}")
        return jsonify({"error": "Failed to create recipe"}), 500


@recipes_api_bp.route("/<recipe_id>", methods=["GET"])
@require_auth_or_guest
def get_recipe(user_id, guest_session_id, recipe_id):
    """
    Get a specific recipe by ID.

    Only returns recipe if it belongs to the current user (or is anonymous for guests).
    """
    try:
        # The key is owner-scoped (u:<id> / g:<session>) and the decorator has
        # already established that identity, so a hit can only be an answer this
        # same owner was previously authorized to receive. That is why the read
        # may sit above the repository call here, unlike the image endpoint,
        # whose key is global and therefore must re-check access on every hit.
        # Revocation staleness is bounded by the invalidation on every write
        # path below plus TTL_MEDIUM.
        ck = recipe_key(user_id, guest_session_id, recipe_id)
        cached = safe_get(ck)
        if cached is not None:
            return jsonify(cached), 200

        recipe = db_recipe_repository.get_recipe_by_id(recipe_id, user_id, guest_session_id)

        if not recipe:
            return jsonify({"error": "Recipe not found"}), 404

        payload = recipe.to_dict()
        safe_set(ck, payload, timeout=TTL_MEDIUM, max_bytes=MAX_JSON_CACHE_BYTES)
        return jsonify(payload), 200

    except Exception as e:
        logger.error(
            "Error fetching recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )
        return jsonify({"error": "Failed to fetch recipe"}), 500


@recipes_api_bp.route("/<recipe_id>", methods=["PUT"])
@require_auth_or_guest
def update_recipe(user_id, guest_session_id, recipe_id):
    """
    Update an existing recipe.

    Request body:
        {
            "name": "Updated Name",
            "ingredients": [...],
            ... (full recipe data)
        }
    """
    try:
        recipe_data, bad_body = json_object_body()
        if bad_body:
            return bad_body

        if not recipe_data:
            return jsonify({"error": "No recipe data provided"}), 400

        _claim(recipe_id, user_id, guest_session_id, False)
        recipe = db_recipe_repository.update_recipe(
            recipe_id, recipe_data, user_id, guest_session_id
        )

        if not recipe:
            return jsonify({"error": "Recipe not found or update failed"}), 404

        # Publication state (slug/is_public/status) lives on this payload, so a
        # stale entry would keep serving the pre-publish view.
        invalidate_recipe(user_id, guest_session_id, recipe_id)

        return jsonify(recipe.to_dict()), 200

    except WriteConflict as error:
        return _write_conflict(error)
    except db_recipe_repository.RecipeDuplicateError as e:
        # KAN-213: same R1 refusal as create_recipe — an update that trips the
        # (owner, source_slug) partial unique index must reach the client as a
        # deliberate 409 instead of a generic 500. The repository already
        # re-raises RecipeDuplicateError from update_recipe; catching it here
        # keeps the PUT contract symmetric with the POST route above.
        return (
            jsonify({"error": db_recipe_repository.RECIPE_DUPLICATE_ERROR, "code": e.code}),
            409,
        )
    except db_recipe_repository.RecipeSlugError:
        # Fixed message, not str(e): exception text must never reach clients.
        return jsonify({"error": db_recipe_repository.PUBLIC_SLUG_REQUIRED_ERROR}), 400
    except db_recipe_repository.CanonicalRecipeError:
        return jsonify({"error": db_recipe_repository.CANONICAL_RECIPE_LOCKED_ERROR}), 400
    except db_recipe_repository.ManualRecipeError:
        return jsonify({"error": db_recipe_repository.MANUAL_RECIPE_UNPUBLISHABLE_ERROR}), 400
    except db_recipe_repository.SavedCopyPublishError:
        return jsonify({"error": db_recipe_repository.SAVED_COPY_PUBLISH_ERROR}), 403
    except Exception as e:
        logger.error(
            "Error updating recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )
        return jsonify({"error": "Failed to update recipe"}), 500


@recipes_api_bp.route("/<recipe_id>/write", methods=["DELETE"], defaults={"guarded": True})
@recipes_api_bp.route("/<recipe_id>", methods=["DELETE"])
@require_auth_or_guest
def delete_recipe(user_id, guest_session_id, recipe_id, guarded=False):
    """
    Delete a recipe.

    Only allows deletion if recipe belongs to current user (or is anonymous for guests).
    """
    delete_feedback = request.args.get("delete_feedback")
    feedback_id = request.args.get("expected_feedback_id")
    if delete_feedback not in (None, "false", "true") or (
        delete_feedback != "true" and feedback_id is not None
    ):
        return jsonify({"error": "Invalid feedback deletion choice."}), 400

    try:
        _claim(recipe_id, user_id, guest_session_id, guarded)
        if delete_feedback == "true":
            if not isinstance(user_id, int) or db.session.get(User, user_id) is None:
                return jsonify({"error": "Sign in to delete your feedback."}), 401
            if (
                not feedback_id
                or not feedback_id.isascii()
                or not feedback_id.isdigit()
                or len(feedback_id) > 10
                or not 0 < int(feedback_id) <= 2_147_483_647
            ):
                return jsonify({"error": "Choose the feedback entry to delete."}), 400
            success = db_recipe_repository.delete_recipe(
                recipe_id, user_id, expected_feedback_id=int(feedback_id)
            )
        else:
            success = db_recipe_repository.delete_recipe(recipe_id, user_id, guest_session_id)

        if not success:
            return jsonify({"error": "Recipe not found or delete failed"}), 404

        # Must outrank TTL: a cached row would otherwise survive its own
        # deletion and keep answering 200 for up to TTL_MEDIUM.
        invalidate_recipe(user_id, guest_session_id, recipe_id)

        return jsonify({"message": "Recipe deleted successfully"}), 200

    except WriteConflict as error:
        return _write_conflict(error)
    except db_recipe_repository.CanonicalRecipeError:
        return jsonify({"error": db_recipe_repository.CANONICAL_RECIPE_LOCKED_ERROR}), 400
    except db_recipe_repository.PublishedRecipeDeleteError:
        return jsonify({"error": db_recipe_repository.PUBLISHED_RECIPE_DELETE_ERROR}), 409
    except db_recipe_repository.FeedbackCopyRequiredError:
        return jsonify({"error": "Only a cook's saved copy can be deleted with its feedback."}), 400
    except db_recipe_repository.FeedbackChangedError:
        return (
            jsonify(
                {"error": "Your feedback changed. Check it again.", "code": "feedback_changed"}
            ),
            409,
        )
    except Exception as e:
        logger.error(
            "Error deleting recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )
        return jsonify({"error": "Failed to delete recipe"}), 500


@recipes_api_bp.route("/stats", methods=["GET"])
@require_auth_or_guest
def get_recipe_stats(user_id, guest_session_id):
    """
    Get statistics about user's recipes.

    Returns:
        {
            "total_recipes": 42,
            "user_id": 123 or null
        }
    """
    try:
        ck = recipe_stats_key(user_id, guest_session_id)
        cached = safe_get(ck)
        if cached is not None:
            return jsonify(cached), 200

        count = db_recipe_repository.count_user_recipes(user_id, guest_session_id)

        payload = {
            "total_recipes": count,
            "user_id": user_id,
            "guest_session_id": guest_session_id,
        }
        safe_set(ck, payload, timeout=TTL_SHORT, max_bytes=MAX_JSON_CACHE_BYTES)
        return jsonify(payload), 200

    except Exception as e:
        logger.error(f"Error fetching recipe stats: {e}")
        return jsonify({"error": "Failed to fetch stats"}), 500
