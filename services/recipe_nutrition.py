"""Stored per-serving nutrition for published recipes (KAN-424).

``services.nutrition.calculator`` does the arithmetic; this module keeps the
result. A recipe page reads the stored row, and the first read after a recipe
is published (or after its ingredients, its serving count or the nutrition
tables change) computes and stores it. So every figure a page shows has a
stored source and date, and a recipe that cannot be computed has a stored
reason for the skipped-recipe report.

Nothing here may break a page: any failure means the page shows no nutrition.
"""

import hashlib
import json
import logging
import math
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from extensions import db
from models.recipe import Recipe
from models.recipe_nutrition import RecipeNutrition
from services.nutrition.calculator import compute
from services.nutrition.tables import load_tables
from utils.log_sanitizer import sanitize_log_value

logger = logging.getLogger(__name__)

# Part of the inputs hash, with the tables' own version: bump it when the
# calculation changes and every stored result is recomputed.
ENGINE_VERSION = 2

# Tries at writing a result that is for the recipe as it is at that moment.
_STORE_ATTEMPTS = 3

BRAND_NOTE = (
    "Brands are named only as the source of the nutrition figures. "
    "They are not endorsed or required."
)

# Schema.org NutritionInformation property, page label, stored field, unit.
_FIELDS = (
    ("calories", "Calories", "kcal", "calories"),
    ("fatContent", "Fat", "fat_g", "g"),
    ("saturatedFatContent", "Saturated fat", "saturated_fat_g", "g"),
    ("carbohydrateContent", "Carbohydrate", "carbohydrate_g", "g"),
    ("fiberContent", "Fiber", "fiber_g", "g"),
    ("sugarContent", "Sugars", "sugars_g", "g"),
    ("proteinContent", "Protein", "protein_g", "g"),
    ("sodiumContent", "Sodium", "sodium_mg", "mg"),
)


def _inputs(data: Any) -> dict[str, Any]:
    data = data if isinstance(data, dict) else {}
    return {"servings": data.get("servings"), "ingredients": data.get("ingredients")}


def nutrition_inputs(recipe: Recipe) -> dict[str, Any]:
    return _inputs(recipe.data)


def inputs_hash(inputs: dict[str, Any]) -> str:
    payload = json.dumps(
        {"engine": ENGINE_VERSION, "tables": load_tables().version, "inputs": inputs},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _nearest(value: float, step: float) -> float:
    return math.floor(value / step + 0.5) * step


def label_amount(name: str, value: float) -> str:
    """A stored figure as a US nutrition label states it (21 CFR 101.9(c)).

    The calculation is not more exact than a label, so the page and the JSON-LD
    show label precision; the stored row keeps the unrounded figure.

    - Calories: nearest 5 up to 50, nearest 10 above; under 5 is 0.
    - Fat and saturated fat: nearest 0.5 g under 5 g, nearest gram from 5 g;
      under 0.5 g is 0.
    - Sodium: nearest 5 mg up to 140 mg, nearest 10 mg above; under 5 mg is 0.
    - Carbohydrate, fiber, sugars and protein: nearest gram; under 0.5 g is 0.
    """
    if name == "kcal":
        rounded = 0.0 if value < 5 else _nearest(value, 5 if value <= 50 else 10)
    elif name in ("fat_g", "saturated_fat_g"):
        rounded = 0.0 if value < 0.5 else _nearest(value, 0.5 if value < 5 else 1)
    elif name == "sodium_mg":
        rounded = 0.0 if value < 5 else _nearest(value, 5 if value <= 140 else 10)
    else:
        rounded = 0.0 if value < 0.5 else _nearest(value, 1)
    return str(int(rounded)) if rounded == int(rounded) else f"{rounded:.1f}"


def _stored(recipe_id: str) -> Optional[RecipeNutrition]:
    row: Optional[RecipeNutrition] = RecipeNutrition.query.filter_by(recipe_id=recipe_id).first()
    return row


def _inputs_now(recipe_id: str) -> Optional[dict[str, Any]]:
    """The recipe's inputs as the database has them now, with its row locked.

    The caller's ``Recipe`` was loaded when its request began, and the recipe may
    have been edited since. Where the database has row locks (PostgreSQL), an
    edit waits until this transaction ends, so the check and the write that
    follows it are one step. None when the recipe is gone.
    """
    found = db.session.execute(
        select(Recipe.data).where(Recipe.id == recipe_id).with_for_update()
    ).first()
    return None if found is None else _inputs(found[0])


def store_nutrition(recipe: Recipe) -> RecipeNutrition:
    """Compute a recipe's nutrition and write it over any earlier result.

    Only a result for the recipe as it is now is written: when the recipe
    changed while its figures were being worked out, they are worked out again
    from the new inputs, so a slow request never writes over a newer result.
    """
    recipe_id = recipe.id
    inputs = nutrition_inputs(recipe)
    for _ in range(_STORE_ATTEMPTS):
        digest = inputs_hash(inputs)
        result = compute(inputs)
        ok = result["status"] == "ok"
        values = {
            "inputs_hash": digest,
            "status": result["status"],
            "servings": result.get("servings"),
            "per_serving": result.get("per_serving"),
            "detail": {"lines": result["lines"]} if ok else {"reasons": result["reasons"]},
            "source": result.get("sources"),
            "computed_at": datetime.utcnow(),
        }
        latest = _inputs_now(recipe_id)
        if latest is None:
            raise RuntimeError("recipe no longer exists")
        if inputs_hash(latest) != digest:
            inputs = latest
            continue
        existing = _stored(recipe_id)
        row = existing or RecipeNutrition(recipe_id=recipe_id)
        for name, value in values.items():
            setattr(row, name, value)
        try:
            if existing is None:
                db.session.add(row)
            db.session.commit()
            return row
        except IntegrityError:
            # Another request stored this recipe's row first: write over theirs.
            db.session.rollback()
    raise RuntimeError("could not store nutrition")


def current_nutrition(recipe: Recipe) -> RecipeNutrition:
    """The stored result for the recipe as it is now, computing it when missing or stale."""
    row = _stored(recipe.id)
    if row is not None and row.inputs_hash == inputs_hash(nutrition_inputs(recipe)):
        return row
    return store_nutrition(recipe)


def _page_view(row: RecipeNutrition) -> dict[str, Any]:
    per_serving = row.per_serving or {}
    rows: list[tuple[str, str]] = []
    json_ld: dict[str, str] = {"@type": "NutritionInformation"}
    for prop, label, name, unit in _FIELDS:
        if name not in per_serving:
            continue
        amount = label_amount(name, float(per_serving[name]))
        json_ld[prop] = f"{amount} {unit}"
        rows.append((label, amount if unit == "calories" else f"{amount} {unit}"))
    line_notes: dict[tuple[str, int], str] = {}
    stand_ins: list[str] = []
    brands: list[str] = []
    for line in (row.detail or {}).get("lines", []):
        name = line["name"][:1].upper() + line["name"][1:]
        if line.get("note"):
            line_notes[(line["group"], line["index"])] = line["note"]
        counted = line.get("grams") or line.get("ml")
        if line.get("product") and counted:
            text = f"{name}: {line['product']}"
            if text not in brands:
                brands.append(text)
        elif line.get("stand_in") and counted:
            text = f"{name} is counted as {line['stand_in']}."
            if text not in stand_ins:
                stand_ins.append(text)
    return {
        "json_ld": json_ld,
        "rows": rows,
        "servings": row.servings,
        "computed_on": row.computed_at.date().isoformat(),
        "sources": list(row.source or []),
        "line_notes": line_notes,
        "stand_ins": stand_ins,
        "brands": brands,
        "brand_note": BRAND_NOTE,
    }


def nutrition_for_page(recipe: Recipe) -> Optional[dict[str, Any]]:
    """What the recipe page shows and its JSON-LD carries, or None. Never raises."""
    try:
        row = current_nutrition(recipe)
        if row.status != "ok" or "kcal" not in (row.per_serving or {}):
            return None
        return _page_view(row)
    except Exception as error:  # noqa: BLE001 - a page must render without nutrition
        logger.warning("No nutrition for a recipe page: %s", sanitize_log_value(error))
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("Could not roll back after a failed nutrition read")
        return None
