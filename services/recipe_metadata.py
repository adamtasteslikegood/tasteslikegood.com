"""Search metadata for published recipes (KAN-388).

A pass that runs on the server after a recipe is public. It writes the page
title and meta description to ``recipe_metadata`` and never touches the
generation prompt or the generated recipe. Rules produce a safe baseline; a
model rewrite replaces it when its output passes the same limits.

Pages read the newest version whose inputs still match the recipe, and fall
back to plain truncation when there is none.

The version in use also carries the recipe's cuisine for ``recipeCuisine``
(KAN-423): decided once, from a tag when one names a cuisine and otherwise by
a separate model question, and stored rather than inferred on every render.
"""

import hashlib
import json
import logging
import queue
import re
import threading
import uuid
from typing import Any, Callable, Optional

from flask import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from config import DEFAULT_MODEL, GENAI_HTTP_TIMEOUT_MS
from extensions import db
from models.recipe import Recipe
from models.recipe_metadata import RecipeMetadata
from services.gemini_service import attempt_generation, get_genai_client
from services.pubsub_service import publish_message
from utils.cache_utils import (
    recipe_metadata_building_key,
    recipe_metadata_queued_key,
    safe_add,
    safe_compare_delete,
    safe_set,
)
from utils.log_sanitizer import sanitize_log_value

logger = logging.getLogger(__name__)

METADATA_TOPIC = "recipe-metadata"
# Part of the inputs hash: bump it when the rules or the prompt change, and
# every recipe's current version goes stale and is rebuilt.
ENGINE_VERSION = 1
# One queue message per recipe and content version in this window.
QUEUE_THROTTLE_SECONDS = 3600
# A recipe still on its rule version gets another try at the model rewrite this
# often, when its page is read: after an outage outlasts the queue's retries.
MODEL_RETRY_THROTTLE_SECONDS = 86400
# Queueing runs inside page renders and saves; it must not hold them up.
QUEUE_PUBLISH_TIMEOUT_SECONDS = 2
# After a publish that failed, the next attempt waits this long, not the full window.
QUEUE_FAILED_BACKOFF_SECONDS = 300


def claim_seconds(model_timeout_ms: int) -> int:
    """A build claim that outlasts the model call it guards (KAN-406).

    The claim is the only thing keeping a second worker off the same model call
    and the same unlocked rejection count. The client makes one attempt bounded
    by ``GENAI_HTTP_TIMEOUT_MS``, so a claim a minute longer than that cannot
    expire while the call is still running, whatever that setting is raised to.
    """
    return max(600, -(-model_timeout_ms // 1000) + 60)


# One worker at a time calls the model for a recipe and content version.
BUILD_CLAIM_SECONDS = claim_seconds(GENAI_HTTP_TIMEOUT_MS)
# Model answers that may fail validation for one content version before the
# rule version is final. One: the same content mostly gets the same answer
# (6 of 7 on production), and each further try is another chance for a bad
# answer to pass the keyword guard. Changed content is a new version.
MAX_MODEL_REJECTIONS = 1
# Page renders hand queueing to one background thread; beyond this many
# waiting jobs a render drops its own (a later render asks again).
MAX_BACKGROUND_JOBS = 50

SITE_TITLE_SUFFIX = " · Tasteslikegood.org"
MAX_TITLE_LENGTH = 60
MAX_DESCRIPTION_LENGTH = 155
MIN_MODEL_DESCRIPTION_LENGTH = 70
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_CLAUSE_END = re.compile(r"[,;:](?=\s)")
_DANGLING_WORD = re.compile(r"\s+(?:and|or|with|then|plus|but)$", re.IGNORECASE)
_NUMBER = re.compile(r"\d+")
_FREE_FROM = re.compile(r"\b[a-z]+[- ]free\b")
_UNICODE_HYPHENS = re.compile("[\u2010-\u2015\u2212]")
# Safety and health wording a search snippet must not introduce on its own.
_SAFETY_CLAIM = re.compile(
    r"allerg|celiac|coeliac|intoleran|safe for|\bcures?\b|detox|disease|diabet"
)
# "without nuts", "free of gluten", "no dairy", "non-dairy": the same claim as "x-free".
_ABSENCE = re.compile(r"\b(?:without|free (?:of|from)|no|zero|non)[- ]+[a-z]+")
# Any other way of saying something is absent needs one of these words.
_NEGATION = re.compile(
    r"\b(?:neither|nor|not|never|none|lacks?|lacking|omits?|minus|excludes?|excluding"
    r"|avoids?|skips?|leaves? out|[a-z]+less)\b|n't\b"
)
_WORD = re.compile(r"[a-z]+")
_TITLE_FILLER = frozenset({"recipe", "recipes", "vegan", "and", "with", "the", "for", "style"})

# The cuisines a recipe may be given (KAN-423): a closed list, so every stored
# value is one a search engine groups on. ``CUISINE_NONE`` is the explicit
# answer that no single cuisine fits; NULL means not decided yet.
CUISINES: tuple[str, ...] = (
    "American",
    "Southern",
    "Cajun",
    "Tex-Mex",
    "Southwestern",
    "Mexican",
    "Latin American",
    "Caribbean",
    "Italian",
    "French",
    "Spanish",
    "Greek",
    "Mediterranean",
    "Middle Eastern",
    "North African",
    "African",
    "Ethiopian",
    "British",
    "Irish",
    "German",
    "Eastern European",
    "Indian",
    "Thai",
    "Vietnamese",
    "Korean",
    "Japanese",
    "Chinese",
    "Filipino",
    "Indonesian",
    "Southeast Asian",
    "Asian",
    "Hawaiian",
)
CUISINE_NONE = "none"
_CUISINE_BY_ANSWER = {c.lower(): c for c in CUISINES}

# Tags the generator writes that name a cuisine, lower-cased. Every tag also
# counts in its "x-inspired" and "x style" forms and with hyphens for spaces.
_CUISINE_TAGS: dict[str, str] = {
    "american": "American",
    "southern": "Southern",
    "soul food": "Southern",
    "cajun": "Cajun",
    "tex-mex": "Tex-Mex",
    "southwestern": "Southwestern",
    "southwest": "Southwestern",
    "mexican": "Mexican",
    "latin american": "Latin American",
    "latin": "Latin American",
    "caribbean": "Caribbean",
    "jamaican": "Caribbean",
    "cuban": "Caribbean",
    "italian": "Italian",
    "italian-american": "Italian",
    "tuscan": "Italian",
    "sicilian": "Italian",
    "french": "French",
    "spanish": "Spanish",
    "greek": "Greek",
    "mediterranean": "Mediterranean",
    "middle eastern": "Middle Eastern",
    "lebanese": "Middle Eastern",
    "turkish": "Middle Eastern",
    "north african": "North African",
    "moroccan": "North African",
    "african": "African",
    "ethiopian": "Ethiopian",
    "british": "British",
    "english": "British",
    "english breakfast": "British",
    "irish": "Irish",
    "german": "German",
    "eastern european": "Eastern European",
    "polish": "Eastern European",
    "hungarian": "Eastern European",
    "indian": "Indian",
    "thai": "Thai",
    "thai cuisine": "Thai",
    "vietnamese": "Vietnamese",
    "korean": "Korean",
    "korean bbq": "Korean",
    "japanese": "Japanese",
    "chinese": "Chinese",
    "chinese takeout": "Chinese",
    "filipino": "Filipino",
    "indonesian": "Indonesian",
    "southeast asian": "Southeast Asian",
    "south-east asian": "Southeast Asian",
    "asian": "Asian",
    "hawaiian": "Hawaiian",
}


def _tag_forms(tag: str) -> list[str]:
    spellings = {tag, tag.replace(" ", "-"), tag.replace("-", " ")}
    forms = set(spellings)
    for spelling in spellings:
        for suffix in ("-inspired", " inspired", "-style", " style"):
            forms.add(f"{spelling}{suffix}")
    return sorted(forms)


CUISINE_BY_TAG: dict[str, str] = {
    form: cuisine for tag, cuisine in _CUISINE_TAGS.items() for form in _tag_forms(tag)
}


class MetadataBuildBusy(Exception):
    """The model call for this recipe is claimed, or the claim could not be made."""


class EmptyModelAnswer(RuntimeError):
    """The model returned no text: empty, cut off or safety-blocked (KAN-405).

    Not an answer, so it is not counted as the one permitted rejection. It
    raises instead, and the queue redelivers (five attempts, then dead letter).
    """


# A time or quantity in words is as invented as one in digits.
_QUANTITY_WORD = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty"
    r"|forty|fifty|sixty|ninety|hundred|dozen|half|minutes?|mins?|hours?|overnight)\b"
)

_background_jobs: "queue.Queue[Callable[[], None]]" = queue.Queue(maxsize=MAX_BACKGROUND_JOBS)
_background_thread: Optional[threading.Thread] = None
_background_lock = threading.Lock()


def _drain_background_jobs() -> None:
    while True:
        job = _background_jobs.get()
        try:
            job()
        except Exception as e:
            logger.warning("Background metadata job failed: %s", sanitize_log_value(e))


def _run_in_background(job: Callable[[], None]) -> None:
    """Run ``job`` off the request, inside the app context. Drops it when the line is full.

    A page render must not wait on the cache or the queue: with the cache
    unreachable, each call can block for many seconds. One thread takes those
    waits instead, and a full line means the cache is already struggling.

    The thread is a daemon, so waiting jobs never hold up a worker that is
    exiting: an executor's thread is joined at exit and would run them all first.
    """
    global _background_thread
    app = current_app._get_current_object()  # type: ignore[attr-defined]

    def run() -> None:
        with app.app_context():
            job()

    try:
        _background_jobs.put_nowait(run)
    except queue.Full:
        return
    with _background_lock:
        if _background_thread is None or not _background_thread.is_alive():
            _background_thread = threading.Thread(
                target=_drain_background_jobs, name="recipe-metadata-queue", daemon=True
            )
            _background_thread.start()


def truncate_description(text: str) -> str:
    """``text`` cut to fit a result snippet: at the last sentence end, else a word."""
    text = " ".join(text.split())
    if len(text) <= MAX_DESCRIPTION_LENGTH:
        return text
    head = text[: MAX_DESCRIPTION_LENGTH + 1]
    ends = [m.end() for m in _SENTENCE_END.finditer(head) if m.end() <= MAX_DESCRIPTION_LENGTH]
    if ends and ends[-1] >= 60:
        return head[: ends[-1]]
    cut = head[: MAX_DESCRIPTION_LENGTH - 1].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return f"{cut}…"


def rule_title(name: str) -> str:
    """The recipe name with "Recipe" and the site name, as far as 60 characters allow."""
    name = " ".join(name.split())
    with_keyword = name if "recipe" in name.lower() else f"{name} Recipe"
    for candidate in (
        f"{with_keyword}{SITE_TITLE_SUFFIX}",
        with_keyword,
        f"{name}{SITE_TITLE_SUFFIX}",
    ):
        if len(candidate) <= MAX_TITLE_LENGTH:
            return candidate
    return name


def rule_description(text: str) -> str:
    """Like ``truncate_description``, but a long first sentence ends at a clause, not "…"."""
    cut = truncate_description(text)
    if not cut.endswith("…"):
        return cut
    head = " ".join(text.split())[:MAX_DESCRIPTION_LENGTH]
    clause_ends = [m.start() for m in _CLAUSE_END.finditer(head) if m.start() >= 90]
    if not clause_ends:
        return cut
    return _DANGLING_WORD.sub("", head[: clause_ends[-1]].rstrip()) + "."


def metadata_inputs(recipe: Recipe) -> dict[str, Any]:
    data = recipe.data or {}
    description = data.get("description")
    tags = data.get("tags")
    return {
        "name": recipe.name or "",
        "description": description if isinstance(description, str) else "",
        "tags": (
            [t.strip() for t in tags if isinstance(t, str) and t.strip()]
            if isinstance(tags, list)
            else []
        ),
    }


def inputs_hash(inputs: dict[str, Any]) -> str:
    payload = json.dumps({"engine": ENGINE_VERSION, "inputs": inputs}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _latest(recipe_id: str) -> Optional[RecipeMetadata]:
    row: Optional[RecipeMetadata] = (
        RecipeMetadata.query.filter_by(recipe_id=recipe_id)
        .order_by(RecipeMetadata.version.desc())
        .first()
    )
    return row


def _versions(recipe_id: str, digest: str) -> list[RecipeMetadata]:
    """Newest first: the versions that could be used for content ``digest``."""
    rows: list[RecipeMetadata] = (
        RecipeMetadata.query.filter(
            RecipeMetadata.recipe_id == recipe_id,
            or_(RecipeMetadata.source == "human", RecipeMetadata.inputs_hash == digest),
        )
        .order_by(RecipeMetadata.version.desc())
        .all()
    )
    return rows


def _usable(rows: list[RecipeMetadata], digest: str) -> Optional[RecipeMetadata]:
    """The version to use for content ``digest`` out of ``rows`` (newest first).

    A person's version wins over any build. Otherwise only builds from this
    content count, a model's before a rule's. Choosing by content rather than
    by highest version means a build that lands late or out of order cannot
    hide a good version written before it.
    """
    for row in rows:
        if row.source == "human":
            return row
    matching = [row for row in rows if row.inputs_hash == digest]
    return next((row for row in matching if row.source == "model"), None) or (
        matching[0] if matching else None
    )


def _model_rejections(row: RecipeMetadata) -> int:
    """How many model answers failed validation for this rule version's content."""
    scores = row.scores if isinstance(row.scores, dict) else {}
    count = scores.get("model_rejections")
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def _model_exhausted(row: Optional[RecipeMetadata]) -> bool:
    """True for a rule version whose content the model has had its tries at."""
    return (
        row is not None and row.source == "rule" and _model_rejections(row) >= MAX_MODEL_REJECTIONS
    )


def _record_model_rejection(recipe_id: str, digest: str) -> None:
    """Count a failed-validation answer on the rule version it was meant to replace."""
    row = next((r for r in _versions(recipe_id, digest) if r.source == "rule"), None)
    if row is None:
        return
    # A new dict: a JSON column does not notice a change made in place.
    row.scores = {
        **(row.scores if isinstance(row.scores, dict) else {}),
        "model_rejections": _model_rejections(row) + 1,
    }
    db.session.commit()


def _current(recipe: Recipe) -> Optional[RecipeMetadata]:
    """The version a page may use: a person's, or one built from today's content."""
    digest = inputs_hash(metadata_inputs(recipe))
    return _usable(_versions(recipe.id, digest), digest)


def queue_metadata(recipe_id: str, digest: str, *, model_retry: bool = False) -> None:
    """Ask the worker to build metadata for a recipe and content version. Never raises.

    Throttled per recipe and content version, so a page that renders often or a
    recipe that saves often queues once. Takes plain values, not the recipe, so
    it can run on the background thread without a database session.
    """
    try:
        key = recipe_metadata_queued_key(recipe_id, digest)
        window = QUEUE_THROTTLE_SECONDS
        if model_retry:
            key, window = f"{key}:model", MODEL_RETRY_THROTTLE_SECONDS
        # Only the caller that sets the marker publishes. A cache that is down
        # sets nothing, so nothing is published rather than once per request.
        if not safe_add(key, 1, timeout=window):
            return
        try:
            publish_message(
                METADATA_TOPIC, {"recipe_id": recipe_id}, timeout=QUEUE_PUBLISH_TIMEOUT_SECONDS
            )
        except Exception:
            # Nothing reached the worker: shorten the marker so the next
            # attempt comes after a short backoff, not the whole window.
            safe_set(key, 1, timeout=QUEUE_FAILED_BACKOFF_SECONDS)
            raise
    except Exception as e:
        logger.warning(
            "Could not queue metadata for recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )


def clear_private_queue_markers(recipe: Recipe) -> None:
    """Release throttles for a delivery consumed while the locked recipe is private."""
    from utils.cache_utils import safe_delete

    digest = inputs_hash(metadata_inputs(recipe))
    key = recipe_metadata_queued_key(recipe.id, digest)
    safe_delete(key)
    safe_delete(f"{key}:model")


def metadata_for_page(recipe: Recipe) -> Optional[RecipeMetadata]:
    """Current metadata for a public page, queueing a build when one is owed.

    None owes a build now. A rule version owes another try at the model
    rewrite, at most once a day, unless the model's answer for this content
    was already rejected; so does a version with no cuisine decided yet
    (KAN-423). The queueing runs in the background, so the render never waits
    on the cache or the queue.
    """
    digest = inputs_hash(metadata_inputs(recipe))
    current = _usable(_versions(recipe.id, digest), digest)
    if (
        current is None
        or (current.source == "rule" and not _model_exhausted(current))
        or current.cuisine is None
    ):
        recipe_id, retry = recipe.id, current is not None
        _run_in_background(lambda: queue_metadata(recipe_id, digest, model_retry=retry))
    return current


def queue_if_missing(recipe: Recipe) -> None:
    """After a save: queue a build for missing metadata or cuisine on a public recipe."""
    # Read before anything can fail: after a rollback the id would need the
    # database again, and an error here must never fail a save that committed.
    recipe_id = recipe.id
    try:
        if not recipe.is_public:
            return
        digest = inputs_hash(metadata_inputs(recipe))
        current = _usable(_versions(recipe_id, digest), digest)
        missing = current is None
        undecided = current is not None and current.cuisine is None
        # End the read transaction so the cache and queue calls hold no connection.
        db.session.commit()
        if missing or undecided:
            queue_metadata(recipe_id, digest, model_retry=undecided)
    except Exception as e:
        db.session.rollback()
        logger.warning(
            "Could not check metadata for recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )


def cuisine_from_tags(tags: list[str]) -> Optional[str]:
    """The cuisine the first cuisine-naming tag maps to, else None."""
    return next((CUISINE_BY_TAG[t.lower()] for t in tags if t.lower() in CUISINE_BY_TAG), None)


def _cuisine_prompt(inputs: dict[str, Any]) -> str:
    return (
        "Name the cuisine of this vegan recipe.\n"
        f"Recipe name: {inputs.get('name', '')}\n"
        f"Recipe description: {inputs.get('description', '')}\n"
        f"Tags: {', '.join(inputs.get('tags') or [])}\n"
        f"Answer with exactly one of these, spelled as written: {', '.join(CUISINES)}.\n"
        f"Answer {CUISINE_NONE} when the recipe does not clearly belong to one cuisine on the "
        "list: most everyday baking, snacks, smoothies and comfort food do not. Do not guess "
        "from a single ingredient.\n"
        "Return only the answer, no other words."
    )


def parse_model_cuisine(text: str) -> Optional[str]:
    """A ``CUISINES`` member or ``CUISINE_NONE`` when the answer names one, else None."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0]
    answer = " ".join(cleaned.strip().strip("`\"'*.").lower().split())
    if answer == CUISINE_NONE:
        return CUISINE_NONE
    return _CUISINE_BY_ANSWER.get(answer) or _CUISINE_BY_ANSWER.get(answer.replace(" ", "-"))


def _store_cuisine_once(
    row_id: int, recipe_id: str, expected_digest: str, cuisine: str
) -> Optional[str]:
    """Atomically store the first current-content cuisine decision for a public recipe."""
    # Serialize against recipe edits and refresh past any identity-map copy:
    # an answer prompted from old content must not become the recipe's
    # permanent, inherited cuisine after that content changes.
    recipe = (
        Recipe.query.populate_existing().filter_by(id=recipe_id).with_for_update().one_or_none()
    )
    if (
        recipe is None
        or not recipe.is_public
        or inputs_hash(metadata_inputs(recipe)) != expected_digest
    ):
        db.session.commit()
        return None
    RecipeMetadata.query.filter(
        RecipeMetadata.id == row_id,
        RecipeMetadata.cuisine.is_(None),
    ).update({"cuisine": cuisine}, synchronize_session=False)
    db.session.commit()
    # The bulk update deliberately bypasses the identity map. Reload so a
    # caller holding a stale row gets the decision that actually won.
    db.session.expire_all()
    fresh = db.session.get(RecipeMetadata, row_id)
    stored = fresh.cuisine if fresh is not None else None
    db.session.commit()
    return stored


def fill_cuisine(
    row: RecipeMetadata, inputs: dict[str, Any], *, use_model: bool = True
) -> Optional[str]:
    """Decide the cuisine from the recipe's ``inputs`` and store it on ``row`` (KAN-423).

    Returns the cuisine, or None when it is still undecided. The inputs are the
    recipe's current content, not the version's own: a person's version carries
    none, and the cuisine is the recipe's whichever version is in use.

    A tag that names a cuisine decides it without a model call. Otherwise one
    short model question, separate from the title rewrite so the title prompt
    and ``ENGINE_VERSION`` stay as they are and no title is rebuilt for this.
    An answer outside the list leaves the cuisine undecided; the next page read
    asks again, at most once a day. A model call that raises propagates, so the
    queue redelivers.
    """
    tags = [t for t in inputs.get("tags") or [] if isinstance(t, str)]
    cuisine = cuisine_from_tags(tags)
    if cuisine is None:
        if not use_model:
            return None
        client = get_genai_client(None)
        if client is None:
            return None
        row_id, recipe_id = row.id, row.recipe_id
        claim = recipe_metadata_building_key(recipe_id, inputs_hash(inputs))
        token = uuid.uuid4().hex
        # End the read transaction: the cache check and model call must not
        # hold a pooled connection.
        db.session.commit()
        if not safe_add(claim, token, timeout=BUILD_CLAIM_SECONDS):
            raise MetadataBuildBusy(recipe_id)
        try:
            # A delivery may have waited behind the worker that decided it.
            fresh = db.session.get(RecipeMetadata, row_id)
            if fresh is None:
                return None
            if fresh.cuisine is not None:
                stored: str = fresh.cuisine
                return stored
            # The freshness read opened a transaction; release its pooled
            # connection before the model request, which can take minutes.
            db.session.commit()
            text = attempt_generation(client, DEFAULT_MODEL, _cuisine_prompt(inputs))
            cuisine = parse_model_cuisine(text)
            if cuisine is None:
                logger.info(
                    "Model cuisine for recipe %s failed validation; left undecided",
                    sanitize_log_value(recipe_id),
                )
                return None
            return _store_cuisine_once(row_id, recipe_id, inputs_hash(inputs), cuisine)
        finally:
            safe_compare_delete(claim, token)
    return _store_cuisine_once(row.id, row.recipe_id, inputs_hash(inputs), cuisine)


def _model_prompt(inputs: dict[str, Any]) -> str:
    return (
        "Write the search-result title and meta description for this vegan recipe page.\n"
        f"Recipe name: {inputs['name']}\n"
        f"Recipe description: {inputs['description']}\n"
        f"Tags: {', '.join(inputs['tags'])}\n"
        "Rules:\n"
        f"- title: at most {MAX_TITLE_LENGTH - len(SITE_TITLE_SUFFIX)} characters if you can, "
        f"never more than {MAX_TITLE_LENGTH}. It names the dish plainly and contains the word "
        '"Recipe". No site name, no quotes, no emoji.\n'
        f"- description: {MIN_MODEL_DESCRIPTION_LENGTH + 40} to {MAX_DESCRIPTION_LENGTH} "
        "characters, complete sentences ending in a full stop. Say what the dish is and what "
        "makes it worth cooking. Do not end with an ellipsis.\n"
        "- Use only facts stated above. Do not add times, quantities, ingredients or claims "
        "that are not there. Make no dietary, allergen or health claim beyond what is stated.\n"
        'Return only a JSON object: {"title": "...", "description": "..."}'
    )


def _parse_model_output(text: str, inputs: dict[str, Any]) -> Optional[tuple[str, str]]:
    """(title, description) when the model's answer passes every limit, else None."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        parsed = json.loads(cleaned)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    title, description = parsed.get("title"), parsed.get("description")
    if not isinstance(title, str) or not isinstance(description, str):
        return None
    title = " ".join(title.split())
    description = " ".join(description.split())
    # Text PostgreSQL cannot store: a NUL or other control character, or a lone
    # surrogate (not valid UTF-8). None of them belong in a snippet either.
    if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in f"{title}{description}"):
        return None
    if not title or len(title) > MAX_TITLE_LENGTH or "recipe" not in title.lower():
        return None
    if "tasteslikegood" in title.lower():
        return None
    if not MIN_MODEL_DESCRIPTION_LENGTH <= len(description) <= MAX_DESCRIPTION_LENGTH:
        return None
    if description[-1] not in ".!?" or "…" in description or description.endswith("..."):
        return None
    # A number the recipe never mentioned is an invented time or quantity.
    source_text = " ".join([inputs["name"], inputs["description"], *inputs["tags"]])
    known = set(_NUMBER.findall(source_text))
    if any(n not in known for n in _NUMBER.findall(f"{title} {description}")):
        return None
    # Likewise a "nut-free" or "gluten free" that is not one of the recipe's tags.
    # Only a tag states one plainly: prose can negate it ("cannot be called nut-free").
    answer_lower = _UNICODE_HYPHENS.sub("-", f"{title} {description}".lower())
    tagged = {" ".join(tag.lower().replace("-", " ").split()) for tag in inputs["tags"]}
    if any(c.replace("-", " ") not in tagged for c in _FREE_FROM.findall(answer_lower)):
        return None
    # The same claim in other words ("without nuts", "no dairy") must be in the
    # recipe's name or tags, and a time or quantity in words must be in its text.
    stated = " ".join([inputs["name"], *inputs["tags"]]).lower().replace("-", " ")
    stated = " ".join(_UNICODE_HYPHENS.sub(" ", stated).split())
    if any(
        " ".join(c.replace("-", " ").split()) not in stated for c in _ABSENCE.findall(answer_lower)
    ):
        return None
    source_words = set(re.findall(r"[a-z]+", _UNICODE_HYPHENS.sub("-", source_text.lower())))
    if any(w not in source_words for w in _QUANTITY_WORD.findall(answer_lower)):
        return None
    if _SAFETY_CLAIM.search(answer_lower):
        return None
    # Negation in any other form ("neither nuts nor gluten", "dairyless") is
    # refused unless the recipe's name or tags use the same word.
    stated_words = set(_WORD.findall(stated))
    if any(w not in stated_words for m in _NEGATION.findall(answer_lower) for w in m.split()):
        return None
    # The title names this dish: its words come from the recipe, not from elsewhere.
    if any(
        w not in source_words and w not in _TITLE_FILLER
        for w in _WORD.findall(_UNICODE_HYPHENS.sub("-", title.lower()))
    ):
        return None
    if len(f"{title}{SITE_TITLE_SUFFIX}") <= MAX_TITLE_LENGTH:
        title = f"{title}{SITE_TITLE_SUFFIX}"
    return title, description


def build_metadata(recipe: Recipe, *, use_model: bool = True) -> Optional[RecipeMetadata]:
    """Write a new metadata version for ``recipe`` when its current one is missing or weaker.

    The rule output is always saved first when it is new, so a failed model
    call still leaves the page better than truncation. A model call that raises,
    or answers with no text, is re-raised after that save, so the queue retries
    it. An answer that fails
    validation is counted on the rule version, and once the count reaches
    ``MAX_MODEL_REJECTIONS`` the model is not asked again for that content.

    The version returned also gets its cuisine decided when it has none yet
    (KAN-423), including a model version written before cuisines were stored.
    A tag that names the cuisine decides it on the current or newly seeded
    metadata before the model is asked for a title, so a failing title call
    does not leave that cuisine undecided.
    """
    current = _current(recipe)
    if current is not None and current.cuisine is None:
        fill_cuisine(current, metadata_inputs(recipe), use_model=False)
    row = _build_title_and_description(recipe, use_model=use_model)
    if row is not None and row.cuisine is None:
        fill_cuisine(row, metadata_inputs(recipe), use_model=use_model)
    return row


def _build_title_and_description(
    recipe: Recipe, *, use_model: bool = True
) -> Optional[RecipeMetadata]:
    inputs = metadata_inputs(recipe)
    digest = inputs_hash(inputs)
    latest = _usable(_versions(recipe.id, digest), digest)
    fresh = latest is not None
    if latest is not None and latest.source != "rule":
        return latest

    def save(title: str, description: str, source: str, model: Optional[str]) -> RecipeMetadata:
        for _attempt in range(3):
            newest = _latest(recipe.id)
            decided = (
                RecipeMetadata.query.filter(
                    RecipeMetadata.recipe_id == recipe.id,
                    RecipeMetadata.cuisine.isnot(None),
                )
                .order_by(RecipeMetadata.version.desc())
                .first()
            )
            row = RecipeMetadata(
                recipe_id=recipe.id,
                version=(newest.version + 1) if newest else 1,
                seo_title=title,
                meta_description=description,
                source=source,
                model=model,
                inputs_hash=digest,
                inputs=inputs,
                # The cuisine is the recipe's, decided once: a new version keeps it.
                cuisine=decided.cuisine if decided else None,
            )
            db.session.add(row)
            try:
                db.session.commit()
                return row
            except IntegrityError:
                # Another build took this version number. If it was for this
                # content and no weaker than this one, use it; if not, take
                # the next number.
                db.session.rollback()
                theirs = _usable(_versions(recipe.id, digest), digest)
                if theirs is not None and (theirs.source != "rule" or source == "rule"):
                    return theirs
        raise RuntimeError("could not allocate a metadata version")

    if not fresh:
        latest = save(
            rule_title(inputs["name"]),
            rule_description(inputs["description"]) if inputs["description"] else "",
            "rule",
            None,
        )
        if latest.cuisine is None:
            fill_cuisine(latest, inputs, use_model=False)
    if not use_model or _model_exhausted(latest):
        # Also what answers a message queued before the rejection was
        # recorded: finished work, not a claim to wait on.
        return latest
    client = get_genai_client(None)
    if client is None:
        return latest
    # End the read transaction: the model call can take minutes and must not
    # hold a pooled database connection while it does. The id is read first:
    # a commit expires the recipe, and reading it afterwards opens a new one.
    recipe_id = recipe.id
    db.session.commit()
    # One model call at a time per recipe and content: a second delivery that
    # arrives while this one is running leaves the work to it.
    # A claim that is held or cannot be made is not finished work: the caller
    # asks for redelivery, which finds the model version once the holder saves it.
    claim = recipe_metadata_building_key(recipe_id, digest)
    token = uuid.uuid4().hex
    if not safe_add(claim, token, timeout=BUILD_CLAIM_SECONDS):
        raise MetadataBuildBusy(recipe_id)

    def release() -> None:
        # Atomically release only this worker's claim: an expired claim may
        # already have been acquired by another worker.
        safe_compare_delete(claim, token)

    try:
        text = attempt_generation(client, DEFAULT_MODEL, _model_prompt(inputs))
        if not text.strip():
            raise EmptyModelAnswer(recipe_id)
        answer = _parse_model_output(text, inputs)
        if answer is None:
            logger.info(
                "Model metadata for recipe %s failed validation; keeping the rule version",
                sanitize_log_value(recipe_id),
            )
            # Recorded where the next page read and the next delivery look,
            # so neither asks the model for this content again.
            _record_model_rejection(recipe_id, digest)
            release()
            return _usable(_versions(recipe_id, digest), digest)
        # The model call takes seconds. Whatever was written meanwhile wins: a
        # person's version, or a build from content the recipe has since moved to.
        db.session.refresh(recipe)
        newest = _usable(_versions(recipe_id, digest), digest)
        if inputs_hash(metadata_inputs(recipe)) != digest or (
            newest is not None and newest.source != "rule"
        ):
            release()
            return newest
        row = save(answer[0], answer[1], "model", DEFAULT_MODEL)
        release()
        return row
    except Exception:
        # The model call or the save failed: let the redelivery try again
        # rather than find the claim still held.
        release()
        raise
