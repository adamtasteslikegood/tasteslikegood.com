"""Stored per-serving nutrition for published recipes (KAN-424).

``services.nutrition.calculator`` does the arithmetic; this module keeps the
result. When enabled, publication attempts to compute and store it, and
a recipe page repairs missing or stale results. Every figure a page shows has a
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

from flask import current_app, has_app_context
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from extensions import db
from models.recipe import Recipe
from models.recipe_nutrition import RecipeNutrition
from services.nutrition.calculator import compute
from services.nutrition.choices import restrictions
from services.nutrition.tables import load_tables
from services.public_seo import _format_ingredient
from utils.log_sanitizer import sanitize_log_value

logger = logging.getLogger(__name__)

# Part of the inputs hash, with the tables' own version: bump it when the
# calculation changes and every stored result is recomputed.
ENGINE_VERSION = 6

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


def _inputs(data: Any, name: Optional[str] = None) -> dict[str, Any]:
    data = data if isinstance(data, dict) else {}
    inputs = {"servings": data.get("servings"), "ingredients": data.get("ingredients")}
    limits = restrictions(data) | restrictions({"name": name})
    if limits:
        inputs["tags"] = sorted(limits)
    return inputs


def nutrition_inputs(recipe: Recipe) -> dict[str, Any]:
    return _inputs(recipe.data, recipe.name)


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


class RecipeNoLongerPublic(RuntimeError):
    pass


def nutrition_enabled() -> bool:
    return has_app_context() and current_app.config.get("RECIPE_NUTRITION_ENABLED") is True


def _stored(session: Session, recipe_id: str) -> Optional[RecipeNutrition]:
    return session.scalars(select(RecipeNutrition).filter_by(recipe_id=recipe_id)).first()


def _inputs_now(session: Session, recipe_id: str) -> Optional[dict[str, Any]]:
    """The recipe's inputs as the database has them now, with its row locked.

    The caller's ``Recipe`` was loaded when its request began, and the recipe may
    have been edited since. Where the database has row locks (PostgreSQL), an
    edit waits until this transaction ends, so the check and the write that
    follows it are one step. None when the recipe is gone or private.
    """
    found = session.execute(
        select(Recipe.data, Recipe.name)
        .where(Recipe.id == recipe_id, Recipe.is_public.is_(True))
        .with_for_update()
    ).first()
    return None if found is None else _inputs(found[0], found[1])


def store_nutrition(recipe: Recipe) -> Optional[RecipeNutrition]:
    """Compute and store a recipe's nutrition, or return None when disabled.

    Only a result for the recipe as it is now is written: when the recipe
    changed while its figures were being worked out, they are worked out again
    from the new inputs, so a slow request never writes over a newer result.
    """
    if not nutrition_enabled():
        return None
    return _store(recipe.id, nutrition_inputs(recipe))


def _store(recipe_id: str, inputs: dict[str, Any]) -> RecipeNutrition:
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
        with Session(db.engine, expire_on_commit=False) as session:
            latest = _inputs_now(session, recipe_id)
            if latest is None:
                raise RecipeNoLongerPublic("recipe no longer public")
            if inputs_hash(latest) != digest:
                inputs = latest
                continue
            existing = _stored(session, recipe_id)
            row = existing or RecipeNutrition(recipe_id=recipe_id)
            for name, value in values.items():
                setattr(row, name, value)
            try:
                if existing is None:
                    session.add(row)
                session.commit()
                return row
            except IntegrityError:
                continue
    raise RuntimeError("could not store nutrition")


def current_nutrition(recipe: Recipe) -> Optional[RecipeNutrition]:
    """Return None when disabled; otherwise repair a missing or stale result."""
    if not nutrition_enabled():
        return None
    return _current(recipe.id, nutrition_inputs(recipe))


def _current(recipe_id: str, inputs: dict[str, Any]) -> RecipeNutrition:
    with Session(db.engine) as session:
        row = _stored(session, recipe_id)
        if row is not None and row.inputs_hash == inputs_hash(inputs):
            return row
    return _store(recipe_id, inputs)


def refresh_published_nutrition(recipe_id: str) -> None:
    if not nutrition_enabled():
        return
    try:
        with Session(db.engine) as session:
            data = session.execute(
                select(Recipe.data, Recipe.name).where(
                    Recipe.id == recipe_id, Recipe.is_public.is_(True)
                )
            ).first()
        if data is not None:
            _current(recipe_id, _inputs(data[0], data[1]))
    except RecipeNoLongerPublic:
        return
    except Exception as error:  # noqa: BLE001 - publication has already succeeded
        logger.warning("Could not refresh published nutrition: %s", sanitize_log_value(error))


def _comparison(line: dict[str, Any], ingredient: dict[str, Any]) -> dict[str, Any]:
    original = _format_ingredient(ingredient)
    quantity = line.get("grams") or line.get("ml")
    if not quantity:
        return {"original": original, "note": line.get("note")}
    food = load_tables().foods[line["food"]]
    amount = f"{quantity:.3f}".rstrip("0").rstrip(".")
    portion = (line.get("portion") or "").removesuffix(" (FoodData Central portion)")
    return {
        "original": original,
        "amount": f"{amount} {'ml' if 'ml' in line else 'g'}",
        "label": food.label,
        "product": line.get("product"),
        "portion": portion,
        "note": line.get("note"),
        "fdc_id": line.get("fdc_id"),
    }


def _page_view(row: RecipeNutrition, inputs: dict[str, Any]) -> dict[str, Any]:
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
    lines = (row.detail or {}).get("lines", [])
    positions = {(line["group"], line["index"]): line for line in lines}
    comparisons = {
        group: [
            _comparison(positions[(group, i)], ingredient)
            for i, ingredient in enumerate(ingredients)
        ]
        for group, ingredients in inputs["ingredients"].items()
        if ingredients
    }
    choices: dict[str, set[str]] = {}
    for line in lines:
        choices.setdefault(line["name"].casefold(), set()).add(line.get("food", ""))
    for line in lines:
        group, index = line["group"], line["index"]
        name = line["name"][:1].upper() + line["name"][1:]
        if line.get("note"):
            line_notes[(group, index)] = line["note"]
        counted = line.get("grams") or line.get("ml")
        if line.get("product") and counted:
            text = f"{name}: {line['product']}"
            if text not in brands:
                brands.append(text)
        elif line.get("stand_in") and counted and len(choices[name.casefold()]) == 1:
            text = f"{name} is counted as {line['stand_in']}."
            if text not in stand_ins:
                stand_ins.append(text)
    return {
        "json_ld": json_ld,
        "rows": rows,
        "servings": row.servings,
        "computed_on": row.computed_at.date().isoformat(),
        "sources": list(row.source or []),
        "comparisons": comparisons,
        "partial": len(rows) != len(_FIELDS),
        "line_notes": line_notes,
        "stand_ins": stand_ins,
        "brands": brands,
        "brand_note": BRAND_NOTE,
    }


def nutrition_for_page(recipe: Recipe) -> Optional[dict[str, Any]]:
    """What the recipe page shows and its JSON-LD carries, or None. Never raises."""
    if not nutrition_enabled():
        return None
    try:
        inputs = nutrition_inputs(recipe)
        row = _current(recipe.id, inputs)
        if (
            row.inputs_hash != inputs_hash(inputs)
            or row.status != "ok"
            or "kcal" not in (row.per_serving or {})
        ):
            return None
        return _page_view(row, inputs)
    except RecipeNoLongerPublic:
        return None
    except Exception as error:  # noqa: BLE001 - a page must render without nutrition
        logger.warning("No nutrition for a recipe page: %s", sanitize_log_value(error))
        return None
