"""Step sketches on the public surface (KAN-472): the recipe page, its JSON-LD, the image route.

Reads only. Drawing and storing live in ``services.step_images``; nothing here
generates anything, so a page view can never cost a model call.
"""

import logging
import re
from typing import Any

from flask import Response, jsonify, url_for
from flask.typing import ResponseReturnValue

from config import GCS_BUCKET_NAME
from extensions import db
from models.recipe import Recipe
from models.recipe_step_image import RecipeStepImage
from services import gcs_service
from services.generation_orchestration import _traced_cache_get
from services.public_seo import _canonical_url, _step_name
from services.step_images import step_hash
from utils.cache_utils import TTL_IMAGE, recipe_step_image_key, safe_set
from utils.log_sanitizer import sanitize_log_value

logger = logging.getLogger(__name__)

IMAGE_ENDPOINT = "generation_api.serve_recipe_image"
_VERSION = re.compile(r"[0-9a-f]{32}")


def parse_step_version(value: str | None) -> str | None:
    """The ``?step=`` value of the image route: a sketch's version, or None when absent.

    Raises ``ValueError`` for anything else, so a malformed value is a 400 and
    never reaches the database or the bucket.
    """
    if value is None:
        return None
    if not _VERSION.fullmatch(value):
        raise ValueError("unsupported step value")
    return value


def step_sketches(recipe: Recipe, instructions: list[str]) -> list[dict[str, Any] | None]:
    """For each step on the page, its stored sketch or None. Never raises.

    ``src`` is host-relative for the page's ``<img>``; ``url`` is absolute for
    ``HowToStep.image``. Both are the recipe image route, the path robots.txt
    already allows, with the sketch's version as ``?step=``. A step with no
    sketch is None: the page shows its text and the JSON-LD leaves ``image``
    out, with no placeholder in either.
    """
    try:
        rows = {
            row.step_hash: row
            for row in RecipeStepImage.query.filter(
                RecipeStepImage.recipe_id == recipe.id, RecipeStepImage.version.isnot(None)
            ).all()
        }
    except Exception as e:
        # The sketches are an extra: a failed read costs them, not the page.
        db.session.rollback()
        logger.warning(
            "Could not read step sketches for recipe %s: %s",
            sanitize_log_value(recipe.id),
            sanitize_log_value(e),
        )
        return [None] * len(instructions)
    sketches: list[dict[str, Any] | None] = []
    for position, text in enumerate(instructions, start=1):
        row = rows.get(step_hash(text))
        if row is None:
            sketches.append(None)
            continue
        route = {"recipe_id": recipe.id, "step": row.version}
        sketches.append(
            {
                "src": url_for(IMAGE_ENDPOINT, **route),
                "url": _canonical_url(IMAGE_ENDPOINT, **route),
                "width": row.width,
                "height": row.height,
                "alt": f"Sketch of step {position}: {_step_name(text)}",
            }
        )
    return sketches


def serve_step_image(recipe: Recipe, version: str, http_cache_control: str) -> ResponseReturnValue:
    """The bytes of one stored sketch of ``recipe``, or a 404.

    The caller has already decided that this request may read the recipe's
    images. The row is looked up before the cache, so a deleted recipe's
    sketch is gone at once rather than when its cache entry expires.
    """
    row: RecipeStepImage | None = RecipeStepImage.query.filter_by(
        recipe_id=recipe.id, version=version
    ).first()
    if row is None:
        return jsonify({"error": "No image available"}), 404
    key = recipe_step_image_key(recipe.id, version)
    image_bytes = _traced_cache_get(key)
    if image_bytes is None:
        image_bytes = row.image_data
        if image_bytes is None and GCS_BUCKET_NAME:
            image_bytes = gcs_service.download_step_image(GCS_BUCKET_NAME, recipe.id, version)
        if image_bytes is None:
            return jsonify({"error": "No image available"}), 404
        safe_set(key, image_bytes, timeout=TTL_IMAGE)
    return Response(
        image_bytes, mimetype="image/jpeg", headers={"Cache-Control": http_cache_control}
    )
