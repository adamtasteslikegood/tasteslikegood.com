"""Step sketches for published recipes (KAN-472).

One sketch-style illustration per step, drawn by the model named in
``GEMINI_STEP_IMAGE_MODEL`` after a recipe is public: by the backfill script
for recipes already published, and from the queue after a save. Never while a
page renders, and never in the way of a save: a sketch that fails leaves the
step as text.

Sketches live in ``recipe_step_image``, one row per recipe and step text. The
page and the Recipe JSON-LD read them through ``services.public_step_images``.
"""

import hashlib
import io
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from google.genai import types as genai_types
from google.genai.errors import APIError
from httpx import TransportError
from PIL import Image
from sqlalchemy.exc import IntegrityError

from config import DEFAULT_MODEL, GCS_BUCKET_NAME, STEP_IMAGE_MODEL
from extensions import db
from models.recipe import Recipe
from models.recipe_step_image import RecipeStepImage
from services import gcs_service
from services.gemini_service import get_genai_client
from services.image_service import extract_image_bytes
from services.image_variants import make_jpeg_variant
from services.public_seo import _recipe_ingredient_groups, _recipe_instructions
from services.pubsub_service import publish_message
from services.recipe_metadata import METADATA_TOPIC
from utils.cache_utils import (
    recipe_step_images_building_key,
    recipe_step_images_queued_key,
    safe_add,
    safe_compare_delete,
    safe_set,
)
from utils.log_sanitizer import sanitize_log_value

logger = logging.getLogger(__name__)

# Sketch builds ride the metadata topic and its worker route: the same trigger
# (a public recipe was saved), the same retry and dead-letter policy, and no
# topic or subscription to create before a deploy. This field tells them apart.
STEP_IMAGES_JOB = "step_images"
# Tries a step gets before it is left as text and reported, across the queue
# and the backfill together. Edited text is a new step with its own tries.
MAX_ATTEMPTS = 3
# Steps past this many get no sketch: a bound on what one recipe can spend.
# Published recipes have 5 to 12 steps.
MAX_STEPS = 30
# Stored once, as a JPEG at this width. The page shows it at most 480 CSS px
# wide. JPEG because the same file is ``HowToStep.image``, and Google's Recipe
# guidelines take .jpg, .png or .gif there, not WebP.
SKETCH_WIDTH = 800
SKETCH_JPEG_QUALITY = 82
SKETCH_ASPECT_RATIO = "4:3"
# A sketch comes back in about three seconds, and so does its check. The
# client's own timeout is nine minutes, sized for a recipe; one stuck call must
# not hold a build that long.
MODEL_TIMEOUT_MS = 60_000
# One build stops starting new sketches after this long and hands the rest to
# another: a worker request has to end inside Cloud Run's request timeout.
BUILD_BUDGET_SECONDS = 150
# Outlasts a build: its budget, one step that started at the end of it (a
# drawing call and a checking call), and the writes.
BUILD_CLAIM_SECONDS = BUILD_BUDGET_SECONDS + 2 * MODEL_TIMEOUT_MS // 1000 + 90
# One queue message per recipe and set of owed steps in this window.
QUEUE_THROTTLE_SECONDS = 3600
QUEUE_FAILED_BACKOFF_SECONDS = 300
# Queueing runs after a save has committed; it must not hold the response up.
QUEUE_PUBLISH_TIMEOUT_SECONDS = 2
MAX_ERROR_LENGTH = 300
# What goes into the prompt from the recipe, bounded: recipe text is user-editable.
_PROMPT_STEP_CHARS = 600
_PROMPT_INGREDIENTS = 40
_NOT_TRIED = "not attempted yet"
# What the text model is asked about each drawn sketch. Vegan stand-ins look
# like what they replace (a block of vegan butter, a bean patty), so the second
# question names only what cannot be a plant.
_CHECK_PROMPT = (
    "This drawing illustrates one step of a recipe in a vegan cookbook. Answer two questions "
    "about what is visibly in it.\n"
    "writing: does it contain any writing at all? Count captions, titles, step numbers, "
    "handwritten notes, ingredient names, words or letters on jars, bottles and packets, and "
    "numerals. Do not count plain tick marks on a measuring jug or thermometer.\n"
    "animal_product: does it show an animal, a bone, a whole fish or shellfish, a whole egg, "
    "an egg yolk, an eggshell, an egg carton, or a cut of raw meat? Do not count foods that "
    "a vegan kitchen makes from plants and that only resemble animal foods: a block of vegan "
    "butter, plant milk, vegan cheese slices, a plant-based burger patty, seitan or tofu "
    "pieces, tempeh strips, vegan mayonnaise, a scoop of vegan ice cream.\n"
    'Reply with JSON only: {"writing": true or false, "animal_product": true or false}'
)


class StepImagesBusy(Exception):
    """Another build holds this recipe, or the claim could not be made."""


class StepImagesUnavailable(Exception):
    """No sketch can be drawn right now, whatever the step: credentials, model name or quota.

    Not counted as an attempt on any step. ``retry`` is True when waiting can
    fix it (quota), False when only a person can (key, model name).
    """

    def __init__(self, reason: str, *, retry: bool) -> None:
        super().__init__(reason)
        self.retry = retry


class SketchFailed(Exception):
    """One step's sketch failed. Its text is the reason that gets stored and reported."""


@dataclass(frozen=True)
class MissingStep:
    """A step with no stored sketch, and why."""

    position: int
    text: str
    reason: str
    # False once the step is out of tries or past ``MAX_STEPS``.
    owed: bool


@dataclass
class BuildResult:
    drawn: int = 0
    failed: int = 0
    # The budget ran out with owed steps not yet tried.
    unfinished: bool = False


def step_hash(text: str) -> str:
    """Identity of a step: its text, whitespace aside."""
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


def recipe_steps(recipe: Recipe) -> list[str]:
    """The steps as the page and the JSON-LD number them."""
    return _recipe_instructions(recipe.data or {})


def missing_steps(recipe: Recipe) -> list[MissingStep]:
    """Every step of ``recipe`` without a stored sketch, in order, with the reason."""
    rows = {
        row.step_hash: row for row in RecipeStepImage.query.filter_by(recipe_id=recipe.id).all()
    }
    missing: list[MissingStep] = []
    for position, text in enumerate(recipe_steps(recipe), start=1):
        row = rows.get(step_hash(text))
        if row is not None and row.version:
            continue
        if position > MAX_STEPS:
            missing.append(
                MissingStep(position, text, f"beyond the first {MAX_STEPS} steps", False)
            )
        elif row is None or not row.attempts:
            missing.append(MissingStep(position, text, _NOT_TRIED, True))
        else:
            tries = "attempt" if row.attempts == 1 else "attempts"
            why = row.last_error or "no reason recorded"
            reason = f"{row.attempts} failed {tries}, last: {why}"
            missing.append(MissingStep(position, text, reason, row.attempts < MAX_ATTEMPTS))
    return missing


def owed_steps(recipe: Recipe) -> list[MissingStep]:
    """The missing steps that still have a try left."""
    return [step for step in missing_steps(recipe) if step.owed]


def _ingredient_names(data: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for _, group in _recipe_ingredient_groups(data):
        for ingredient in group:
            name = " ".join(str(ingredient.get("name", "") or "").split())[:80]
            if name and name not in names:
                names.append(name)
    return names[:_PROMPT_INGREDIENTS]


def sketch_prompt(
    recipe_name: str, ingredients: list[str], position: int, total: int, text: str
) -> str:
    """The prompt for one step's sketch.

    Every recipe here is vegan, and many are named after what they replace
    ("fried chicken", "egg foo young", "butter"). The model is told so in as
    many words, with the recipe's own ingredient list as a glossary, so that
    it draws the seitan and the vegan butter the recipe uses.

    Three things the wording is there to stop, each seen on the live model: a
    "Step 3 of 11" caption lettered into the picture, labels on every jar, and
    the whole ingredient list laid out around a step that uses two of them.
    """
    step = " ".join(text.split())[:_PROMPT_STEP_CHARS]
    name = " ".join(recipe_name.split())[:200]
    lines = [
        "A wordless hand-drawn cookbook illustration: loose pencil and ink line work with a "
        "light watercolour wash on an off-white ground, seen from slightly above the work "
        "surface. The drawing fills the whole frame: no sheet of paper, sketchbook, page "
        "edge or desk around it.",
        f"It shows one moment in a vegan recipe for {name}. The recipe has {total} steps and "
        f"this is the moment of step {position}: {step}",
        "Draw only what this step does, in the middle of the action: the cookware and tools "
        "it uses, the ingredients it names, and hands only where they help. Leave out "
        "ingredients and dishes that belong to other steps.",
    ]
    if ingredients:
        lines.append(
            "For reference only, to know what the step's words mean, the recipe's "
            f"ingredients are: {', '.join(ingredients)}. Do not lay them out as props."
        )
    lines += [
        "This is a vegan cookbook and every ingredient is made from plants. Where the step "
        "or the recipe's name says butter, milk, buttermilk, cream, cheese, mayonnaise, egg, "
        "honey, chicken, turkey, bacon, steak, burger, sausage, fish or meat, it means the "
        "vegan version in the ingredient list, and that is what to draw. Draw each stand-in "
        "as what it is made of (tempeh as flat brown tempeh strips, seitan as seitan, tofu "
        "as plain white tofu, mushrooms as mushrooms), not as a lookalike of the meat, egg "
        "or dairy food it replaces. When the step compares a food to an animal product "
        '("to resemble chopped egg", "chicken-sized pieces"), draw the plant food '
        "itself and never the thing it is compared to: no egg yolks, no streaky bacon, no "
        "drumsticks. Never draw an animal, a bone, raw or cooked meat, poultry, fish, "
        "seafood, an egg, an eggshell, an egg carton, or packaging that shows an animal. "
        "Nothing may look like raw meat: no pink or red flesh.",
        "It is a scene, not a diagram or an ingredient chart, and it has no writing of any "
        "kind: no caption, title, step number, words, letters, numerals, quantities, labels, "
        "annotations, arrows, logos, speech bubbles, borders or watermarks. Nothing is named "
        "or measured in handwriting beside it. Jars, bottles, tins, bags and packets are "
        "plain and unlabelled, and dials and measuring jugs carry no markings.",
    ]
    return "\n".join(lines)


def _reason(text: str) -> str:
    return " ".join(text.split())[:MAX_ERROR_LENGTH]


def _ask(client: Any, **request: Any) -> Any:
    """One model call, with its errors sorted into the two kinds a build acts on."""
    try:
        return client.models.generate_content(**request)
    except APIError as e:
        message = str(e.message or "")
        # A bad key is a 400 on this API, not a 401.
        if e.code in (401, 403, 404) or (e.code == 400 and "api key" in message.lower()):
            raise StepImagesUnavailable(
                _reason(f"the model call was refused ({e.code}): {message}"), retry=False
            ) from e
        if e.code == 429:
            raise StepImagesUnavailable(
                _reason(f"the model's quota is used up (429): {message}"), retry=True
            ) from e
        raise SketchFailed(_reason(f"the model call failed ({e.code}): {message}")) from e
    except TransportError as e:
        raise SketchFailed(_reason(f"the model call failed: {type(e).__name__}")) from e


def _draw(client: Any, prompt: str) -> bytes:
    """One model call for one sketch: the image bytes as the model returned them."""
    response = _ask(
        client,
        model=STEP_IMAGE_MODEL,
        contents=prompt,
        config=genai_types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=genai_types.ImageConfig(aspect_ratio=SKETCH_ASPECT_RATIO),
            http_options=genai_types.HttpOptions(timeout=MODEL_TIMEOUT_MS),
        ),
    )
    image_bytes = extract_image_bytes(response)
    if not image_bytes:
        candidates = getattr(response, "candidates", None) or []
        finish = getattr(candidates[0], "finish_reason", None) if candidates else None
        feedback = getattr(response, "prompt_feedback", None)
        blocked = getattr(feedback, "block_reason", None)
        detail = getattr(blocked or finish, "name", None) or blocked or finish
        raise SketchFailed(_reason(f"the model returned no image ({detail or 'no reason given'})"))
    return bytes(image_bytes)


def _check(client: Any, jpeg: bytes) -> None:
    """Look at a drawn sketch before it is stored; raise ``SketchFailed`` when it must not be.

    The prompt forbids writing and animal products, and the image model still
    draws them now and then: on the live model about one sketch in six came
    back with misspelled labels or a "Step 4" caption. So the text model reads
    each sketch and answers two yes-or-no questions. A yes is a failed try with
    the reason recorded, and the step's next try draws it again.

    Anything but a clear answer fails the sketch too: this is the check that
    keeps an egg or a fish off a vegan cookbook, so it fails closed.
    """
    response = _ask(
        client,
        model=DEFAULT_MODEL,
        contents=[genai_types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"), _CHECK_PROMPT],
        config=genai_types.GenerateContentConfig(
            temperature=0,
            response_mime_type="application/json",
            http_options=genai_types.HttpOptions(timeout=MODEL_TIMEOUT_MS),
        ),
    )
    try:
        answer = json.loads(getattr(response, "text", None) or "")
        writing, animal = answer["writing"], answer["animal_product"]
    except (ValueError, TypeError, KeyError):
        raise SketchFailed("the sketch could not be checked") from None
    if not isinstance(writing, bool) or not isinstance(animal, bool):
        raise SketchFailed("the sketch could not be checked")
    if animal:
        raise SketchFailed("the sketch showed an animal product")
    if writing:
        raise SketchFailed("the sketch had writing in it")


def _to_jpeg(image_bytes: bytes) -> tuple[bytes, int, int]:
    """The stored form of a sketch, and its size: a JPEG ``SKETCH_WIDTH`` wide."""
    jpeg = make_jpeg_variant(image_bytes, SKETCH_WIDTH, SKETCH_JPEG_QUALITY)
    if jpeg is None:
        raise SketchFailed("the model's image could not be read")
    with Image.open(io.BytesIO(jpeg)) as image:
        return jpeg, image.width, image.height


def _row(recipe_id: str, digest: str) -> RecipeStepImage:
    """This step's row, created when there is none. Staged, not committed."""
    row: RecipeStepImage | None = RecipeStepImage.query.filter_by(
        recipe_id=recipe_id, step_hash=digest
    ).first()
    if row is None:
        row = RecipeStepImage(recipe_id=recipe_id, step_hash=digest, attempts=0)
        db.session.add(row)
    return row


def _record(recipe_id: str, digest: str, **fields: Any) -> None:
    """Write ``fields`` to this step's row, counting the attempt that produced them."""
    for _ in range(2):
        row = _row(recipe_id, digest)
        row.attempts = (row.attempts or 0) + 1
        for name, value in fields.items():
            setattr(row, name, value)
        try:
            db.session.commit()
            return
        except IntegrityError:
            # Another build created the row between the read and the insert:
            # the second pass finds it.
            db.session.rollback()
    raise RuntimeError("could not write the step sketch row")


def _draw_and_store(client: Any, recipe_id: str, digest: str, prompt: str) -> None:
    """Draw one step's sketch, store it and record it. Raises ``SketchFailed`` with the reason."""
    jpeg, width, height = _to_jpeg(_draw(client, prompt))
    _check(client, jpeg)
    version = uuid.uuid4().hex
    in_row: bytes | None = jpeg
    if GCS_BUCKET_NAME:
        if not gcs_service.upload_step_image(GCS_BUCKET_NAME, recipe_id, version, jpeg):
            raise SketchFailed("the sketch could not be stored")
        in_row = None
    _record(
        recipe_id,
        digest,
        version=version,
        width=width,
        height=height,
        model=STEP_IMAGE_MODEL,
        last_error=None,
        image_data=in_row,
    )


def build_step_images(
    recipe: Recipe, *, budget_seconds: float = BUILD_BUDGET_SECONDS
) -> BuildResult:
    """Give every owed step of ``recipe`` one try at its sketch.

    Each sketch is committed as it lands, so a build that dies keeps what it
    drew and the next one draws only what is still missing. A step that fails
    has the attempt and the reason recorded and the build moves on: one failed
    step never costs the other steps theirs.

    Raises ``StepImagesBusy`` when another build holds the recipe and
    ``StepImagesUnavailable`` when no sketch can be drawn at all.
    """
    result = BuildResult()
    owed = owed_steps(recipe)
    if not owed:
        return result
    client = get_genai_client(None)
    if client is None:
        raise StepImagesUnavailable("no Gemini credentials are configured", retry=False)
    # Read everything the prompts need, then end the transaction: the model
    # calls take seconds each and must not hold a pooled connection.
    recipe_id = recipe.id
    name = recipe.name or ""
    ingredients = _ingredient_names(recipe.data or {})
    total = len(recipe_steps(recipe))
    db.session.commit()

    claim = recipe_step_images_building_key(recipe_id)
    token = uuid.uuid4().hex
    if not safe_add(claim, token, timeout=BUILD_CLAIM_SECONDS):
        raise StepImagesBusy(recipe_id)
    started = time.monotonic()
    tried: set[str] = set()
    try:
        for step in owed:
            digest = step_hash(step.text)
            if digest in tried:
                # The same sentence twice in one recipe is one sketch.
                continue
            if time.monotonic() - started > budget_seconds:
                result.unfinished = True
                break
            tried.add(digest)
            prompt = sketch_prompt(name, ingredients, step.position, total, step.text)
            try:
                _draw_and_store(client, recipe_id, digest, prompt)
                result.drawn += 1
            except SketchFailed as e:
                db.session.rollback()
                logger.warning(
                    "Step sketch failed for recipe %s step %d: %s",
                    sanitize_log_value(recipe_id),
                    step.position,
                    sanitize_log_value(e),
                )
                _record(recipe_id, digest, last_error=_reason(str(e)))
                result.failed += 1
    finally:
        # Only this build's claim: an expired one may already be someone else's.
        safe_compare_delete(claim, token)
    return result


def publish_build(recipe_id: str, *, timeout: float | None = None) -> None:
    """Put a sketch build for ``recipe_id`` on the queue. Raises when the publish fails."""
    publish_message(
        METADATA_TOPIC, {"recipe_id": recipe_id, "job": STEP_IMAGES_JOB}, timeout=timeout
    )


def queue_if_missing(recipe: Recipe) -> None:
    """After a save: queue a build when a public recipe has steps owed a sketch. Never raises.

    The save has already committed. Throttled per recipe and set of owed steps,
    so a recipe that saves often queues once, and a step that changed queues
    again.
    """
    # Read before anything can fail: an error here must never fail the save.
    recipe_id = recipe.id
    try:
        if not recipe.is_public:
            return
        owed = sorted({step_hash(step.text) for step in owed_steps(recipe)})
        # End the read transaction so the cache and queue calls hold no connection.
        db.session.commit()
        if not owed:
            return
        digest = hashlib.sha256("|".join(owed).encode("utf-8")).hexdigest()[:16]
        key = recipe_step_images_queued_key(recipe_id, digest)
        # Only the caller that sets the marker publishes. A cache that is down
        # sets nothing, so nothing is published rather than once per save.
        if not safe_add(key, 1, timeout=QUEUE_THROTTLE_SECONDS):
            return
        try:
            publish_build(recipe_id, timeout=QUEUE_PUBLISH_TIMEOUT_SECONDS)
        except Exception:
            # Nothing reached the worker: let the next save try after a short
            # backoff, not the whole window.
            safe_set(key, 1, timeout=QUEUE_FAILED_BACKOFF_SECONDS)
            raise
    except Exception as e:
        db.session.rollback()
        logger.warning(
            "Could not queue step sketches for recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )


def deliver_build(recipe: Recipe) -> tuple[str, int]:
    """Run one queued build and say how the worker should answer the queue.

    200 acknowledges the message. 500 or 503 asks for it again: a step failed
    and has a try left, the quota is used up, or another delivery holds the
    recipe. Redelivery is what spaces a step's tries apart.
    """
    recipe_id = recipe.id
    try:
        result = build_step_images(recipe)
        if result.unfinished:
            # Out of time, not out of work: a fresh message carries on, and
            # this one is done.
            publish_build(recipe_id)
            return "ok", 200
        current = db.session.get(Recipe, recipe_id)
        if current is not None and current.is_public and owed_steps(current):
            return "retry", 500
        return "ok", 200
    except StepImagesBusy:
        db.session.rollback()
        return "busy", 503
    except StepImagesUnavailable as e:
        db.session.rollback()
        logger.error(
            "Step sketches unavailable for recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )
        # A refused key or model name fails the same way on every delivery.
        return ("retry", 500) if e.retry else ("ok", 200)
    except Exception as e:
        db.session.rollback()
        logger.error(
            "Step sketch build failed for recipe %s: %s",
            sanitize_log_value(recipe_id),
            sanitize_log_value(e),
        )
        return "error", 500
