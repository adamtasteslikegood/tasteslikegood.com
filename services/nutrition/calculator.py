"""Per-serving nutrition from a recipe's ingredient list (KAN-424).

The contract, fail closed:

- Every ingredient name must be in the ingredient map.
- Every amount must be one positive number, in a unit the unit table converts
  to grams for that food. A range, a missing amount, an unknown unit or a
  count with no declared weight is not computed.
- A vague amount ("a pinch", "to taste") counts only as the vague-amount table
  says, and the line is marked with the amount used.
- Per serving = the recipe total divided by the serving count, which must be
  a positive whole number.
- A nutrient is reported only when every counted food carries a value for it.

A recipe that fails any of these gets no nutrition at all, and ``compute``
returns every reason so the skipped-recipe report can list them.
"""

import math
import re
from fractions import Fraction
from typing import Any, Mapping, Optional

from services.nutrition.tables import NUTRIENTS, Food, Tables, Unit, load_tables

# Oil a recipe fries in is mostly left in the pan. From this much oil on a line
# that mentions frying, the amount eaten is unknown, so the recipe is skipped.
FRYING_OIL_MIN_GRAMS = 100.0
_FRYING_WORDS = ("fry", "fried")
# A size in the ingredient's name picks that size's weight when the unit only counts.
_SIZE_WORDS = ("small", "medium", "large")
# Broth or salt a recipe boils or simmers something in mostly stays in the pot.
# A line whose notes begin that way is skipped for the same reason. "Plus extra
# for boiling" does not match: there the stated amount is the part that is eaten.
_COOKING_LIQUID = re.compile(r"^\W*for (?:par)?(?:boiling|simmering|poaching|brining|blanching)\b")

REASON_TEXT = {
    "yield_missing": "no positive whole serving count",
    "no_ingredients": "no ingredient that counts",
    "ingredient_unmatched": "ingredient not in the ingredient map",
    "amount_unparseable": "amount is not one positive number",
    "amount_vague": "vague amount with no declared allowance",
    "unit_unknown": "unit not in the unit table",
    "unit_not_convertible": "no declared weight for this unit of this food",
    "frying_oil": "frying oil: the amount absorbed is unknown",
    "cooking_liquid": "used for boiling or simmering: the amount eaten is unknown",
}


def serving_count(value: Any) -> Optional[int]:
    """``recipeYield`` as a positive whole number of servings, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


def _amount(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _measure_text(amount: float, unit: str) -> str:
    fraction = Fraction(amount).limit_denominator(16)
    if fraction.denominator == 1:
        return f"{fraction.numerator} {unit}"
    whole, rest = divmod(fraction.numerator, fraction.denominator)
    text = f"{rest}/{fraction.denominator}"
    return f"{whole} {text} {unit}" if whole else f"{text} {unit}"


def _grams(food: Food, amount: float, unit: Unit) -> Optional[float]:
    if unit.kind == "weight":
        return amount * unit.factor
    if unit.kind == "volume":
        if unit.name in food.volume_grams:
            return amount * food.volume_grams[unit.name]
        return None if food.grams_per_ml is None else amount * unit.factor * food.grams_per_ml
    if unit.kind == "count":
        each = food.portions.get(unit.name)
        return None if each is None else amount * each
    return None


def _vague(
    tables: Tables, food: Food, amount: float, unit: Unit, servings: int
) -> Optional[tuple[float, str]]:
    """Grams and the page note for a vague line, or None when no rule covers it."""
    for rule in tables.vague_rules:
        if unit.name not in rule.units or food.group != rule.group:
            continue
        if rule.amount is None or rule.unit is None:
            return 0.0, "not counted in the nutrition figures"
        times = {"each": amount, "serving": float(servings), "line": 1.0}[rule.per or "line"]
        measure = tables.units[rule.unit]
        grams = _grams(food, rule.amount * times, measure)
        if grams is None:
            return None
        note = f"counted as {_measure_text(rule.amount * times, rule.unit)}"
        if rule.per == "serving":
            note += f" ({_measure_text(rule.amount, rule.unit)} per serving)"
        return grams, f"{note} for the nutrition figures"
    return None


def _skip(code: str, name: str = "", detail: str = "") -> dict[str, str]:
    reason = {"code": code, "ingredient": name, "detail": detail}
    return {k: v for k, v in reason.items() if v}


def _line(
    tables: Tables, ingredient: Mapping[str, Any], servings: int
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, str]]]:
    """One ingredient as a counted line, or the reason it cannot be counted."""
    name = str(ingredient.get("name", "") or "").strip()
    if tables.is_not_food(name):
        return {"name": name, "grams": 0.0}, None
    match = tables.match(name)
    if match is None:
        words = tables.normalise(name).split()
        if words and words[0] in _SIZE_WORDS:
            match = tables.match(" ".join(words[1:]))  # "small yellow onion" is an onion
    if match is None:
        return None, _skip("ingredient_unmatched", name)
    food = match.food
    amount = _amount(ingredient.get("amount"))
    if amount is None:
        return None, _skip("amount_unparseable", name, repr(ingredient.get("amount")))
    raw_unit = ingredient.get("units", "")
    unit = tables.unit(raw_unit if raw_unit is not None else "")
    if unit is None:
        return None, _skip("unit_unknown", name, str(raw_unit))
    if unit.kind == "count" and unit.name == "each":
        # "2 qty Large yellow onions" are two large onions, not two medium ones.
        sizes = [word for word in _SIZE_WORDS if word in tables.normalise(name).split()]
        if len(sizes) == 1:
            unit = tables.units[sizes[0]]
    if unit.kind == "count" and food.group == "oil" and "spray" in tables.normalise(name).split():
        unit = tables.units[
            "spray"
        ]  # "1 can of olive oil spray" is cooking spray, not a can of oil
    line: dict[str, Any] = {"name": name, "food": food.key, "fdc_id": food.fdc_id}
    if unit.kind == "vague":
        counted = _vague(tables, food, amount, unit, servings)
        if counted is None:
            return None, _skip("amount_vague", name, str(raw_unit))
        line["grams"], line["note"] = counted
    else:
        grams = _grams(food, amount, unit)
        if grams is None:
            return None, _skip("unit_not_convertible", name, str(raw_unit))
        line["grams"] = grams
        words = f"{name} {ingredient.get('notes') or ''}".lower()
        if (
            food.group == "oil"
            and grams >= FRYING_OIL_MIN_GRAMS
            and any(word in words for word in _FRYING_WORDS)
        ):
            return None, _skip("frying_oil", name, f"{amount:g} {raw_unit}")
        notes = str(ingredient.get("notes") or "").lower()
        if _COOKING_LIQUID.match(notes) and food.key != "water":
            return None, _skip("cooking_liquid", name, f"{amount:g} {raw_unit}")
    if match.stand_in:
        line["stand_in"] = food.label
    if food.product:
        line["product"] = food.product
    return line, None


def compute(data: Any, tables: Optional[Tables] = None) -> dict[str, Any]:
    """A recipe's per-serving nutrition, or why it has none.

    Returns ``{"status": "ok", "servings", "per_serving", "lines", "sources"}``
    or ``{"status": "skipped", "reasons": [...]}``. ``data`` is the recipe's
    stored JSON; anything malformed in it is a reason, never an exception.
    """
    tables = tables or load_tables()
    data = data if isinstance(data, Mapping) else {}
    reasons: list[dict[str, str]] = []
    servings = serving_count(data.get("servings"))
    if servings is None:
        reasons.append(_skip("yield_missing", detail=repr(data.get("servings"))))

    groups = data.get("ingredients")
    lines: list[dict[str, Any]] = []
    seen = 0
    for group_name, group in (groups.items() if isinstance(groups, Mapping) else ()):
        if not isinstance(group, list):
            seen += 1
            reasons.append(_skip("ingredient_unmatched", detail=f"{group_name}: not a list"))
            continue
        for index, ingredient in enumerate(group):
            seen += 1
            if not isinstance(ingredient, Mapping):
                reasons.append(_skip("ingredient_unmatched", detail="not an ingredient object"))
                continue
            line, reason = _line(tables, ingredient, servings or 1)
            if reason is not None:
                reasons.append(reason)
            elif line is not None:
                lines.append({"group": str(group_name), "index": index, **line})
    if not seen or (not reasons and not any(line["grams"] for line in lines)):
        reasons.append(_skip("no_ingredients"))
    if reasons or servings is None:
        return {"status": "skipped", "reasons": reasons}

    totals: dict[str, Optional[float]] = {nutrient: 0.0 for nutrient in NUTRIENTS}
    used: dict[str, Food] = {}
    for line in lines:
        if not line["grams"] or "food" not in line:
            continue
        food = tables.foods[line["food"]]
        used[food.key] = food
        for nutrient in NUTRIENTS:
            value = food.per_100g.get(nutrient)
            if value is None and nutrient == "saturated_fat_g" and food.per_100g.get("fat_g") == 0:
                value = 0.0  # no fat at all, so no saturated fat
            running = totals[nutrient]
            if value is None or running is None:
                totals[nutrient] = None
            else:
                totals[nutrient] = running + line["grams"] / 100.0 * value
    per_serving = {
        nutrient: round(total / servings, 4)
        for nutrient, total in totals.items()
        if total is not None
    }
    for line in lines:
        line["grams"] = round(line["grams"], 3)
    return {
        "status": "ok",
        "servings": servings,
        "per_serving": per_serving,
        "lines": lines,
        "sources": sorted({food.dataset for food in used.values()}),
    }
