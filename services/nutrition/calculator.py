"""Per-serving nutrition from a recipe's ingredient list (KAN-424).

The contract, fail closed:

- Every ingredient name must be in the ingredient map.
- Every amount must be one positive number and convert to the food's declared
  nutrient basis (grams or milliliters). A range, a missing amount, an unknown unit or a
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

from services.nutrition.choices import SAUCES, choose, restrictions
from services.nutrition.preparation import qualifiers, resolve_preparation
from services.nutrition.tables import NUTRIENTS, Food, Match, Tables, Unit, load_tables

# Keep small amounts used for pan-frying distinct from oil used as a frying bath.
FRYING_OIL_MIN_GRAMS = 100.0
_FRYING_OIL_SHARE = 0.10
_FRYING_WORDS = ("fry", "fried")
# A size in the ingredient's name picks that size's weight when the unit only counts.
_SIZE_WORDS = ("small", "medium", "large")
# Notes that open with the size say it of the item ("large, chopped", "medium
# size, diced"); "small cubes" or "medium-thick sliced" describe the cut.
_SIZE_IN_NOTES = re.compile(r"^\W*(small|medium|large)(?:[- ]sized?)?\s*(?:[,;]|$)")
_COOKING_LIQUID = re.compile(r"^\W*for (?:poaching|brining|blanching)\b")
_BOILING_LIQUID = re.compile(r"^\W*for (?:parboiling|boiling|simmering)\b")
_BOILING_LIQUID_FOODS = frozenset({"water", "vegetable_broth", "low_sodium_vegetable_broth"})
_BOILING_SEASONING_GROUPS = frozenset({"salt", "herb_or_spice"})

_SODIUM_QUALIFIERS = (
    ("low sodium", re.compile(r"\b(?:low|reduced|lower) sodium\b")),
    ("unsalted", re.compile(r"\b(?:unsalted|no salt added)\b")),
)
_PART_USED = re.compile(r"\b(?:scoop(?:ed)? out|discard\w*)\b")
_EXTRA_OIL = re.compile(
    r"plus (\d+(?:\.\d+)?(?:/\d+)?) (?:additional )?(tsp|tbsp|teaspoons?|tablespoons?) "
    r"for greasing(?: (?:the )?(?:skillet|pan))?"
)
_REDUCED_FROM = re.compile(
    r"(?:simmered and )?reduced from (\d+(?:/\d+)?) cups?(?: for stronger flavor)?"
)

REASON_TEXT = {
    "yield_missing": "no positive whole serving count",
    "no_ingredients": "no ingredient that counts",
    "ingredient_unmatched": "ingredient not in the ingredient map",
    "amount_unparseable": "amount is not one positive number",
    "amount_vague": "vague amount with no declared allowance",
    "unit_unknown": "unit not in the unit table",
    "unit_not_convertible": "no declared weight for this unit of this food",
    "cooking_liquid": "used for poaching, brining or blanching: the amount eaten is unknown",
    "cooked_or_dry": "listed as cooked, but only the dry food is in the map",
    "drained_weight": "canned and drained: the weight eaten is unknown",
    "state_negated": "no matching preparation for the food and measure as qualified",
    "portion_unverified": "the measure requires a specific preparation or product",
    "choice_unverified": "no verified record for the specified option or preparation",
    "part_used": "only part of the listed amount is used: the amount eaten is unknown",
    "sodium_variant": "low-sodium or unsalted, but only the salted food is in the map",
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


def _adjust_measure(
    tables: Tables, food: Food, grams: float, notes: str
) -> tuple[Optional[float], Optional[str]]:
    """The starting quantity for a reduction, or an additional measured pan allowance."""
    if food.group == "oil" and "plus" in notes.split():
        if notes in {"plus extra for spraying", "plus extra for brushing or spraying"}:
            spray = _vague(tables, food, 1, tables.units["spray"], 1)
            if not spray:
                return None, None
            return grams + spray[0], f"includes extra spray {spray[1]}"
        measure = _EXTRA_OIL.fullmatch(notes)
    elif food.key == "apple_juice" and "reduced" in notes:
        measure = _REDUCED_FROM.fullmatch(notes)
    elif food.key == "flour" and notes in {
        "plus more for dusting",
        "plus extra for dusting",
        "extra for dusting",
    }:
        return grams, "only the measured flour is counted, not extra flour for dusting"
    else:
        return grams, None
    if not measure:
        return None, None
    try:
        quantity = float(Fraction(measure[1]))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None, None
    unit = tables.units[measure[2]] if food.group == "oil" else tables.units["cup"]
    stated = _grams(food, quantity, unit)
    if not stated or not math.isfinite(stated):
        return None, None
    if food.group == "oil":
        return grams + stated, f"includes {measure[1]} {unit.name} for greasing the pan"
    if stated <= grams:
        return None, None
    return stated, f"counted as {measure[1]} cup before reduction"


def _refine(
    tables: Tables, name: str, notes: str, base: Match, unit: Unit, limits: set[str]
) -> tuple[Optional[Match], float, Optional[str]]:
    """Resolve identity before choosing the preparation and its own portion."""
    detail = qualifiers(name, notes)
    plain = tables.normalise(name)
    for qualifier, pattern in _SODIUM_QUALIFIERS:
        if base.food.key in SAUCES or not pattern.search(detail) or pattern.search(plain):
            continue
        found = tables.match(f"{qualifier} {plain}")
        if not found:
            return None, 1, "sodium_variant"
        base = found
        break
    match = choose(tables, base, name, detail, unit, limits)
    if not match:
        return None, 1, "choice_unverified"
    return resolve_preparation(tables, match, plain, detail, unit)


def _count_unit(tables: Tables, food: Food, unit: Unit, name: str, notes: str) -> Unit:
    """A qualified count may specify a size, or a container of cooking spray."""
    words = tables.normalise(name).split()
    if food.group == "oil" and "spray" in words:
        return tables.units["spray"]
    if unit.name == "each":
        sizes = [word for word in _SIZE_WORDS if word in words]
        noted = _SIZE_IN_NOTES.match(notes)
        if not sizes and noted:
            sizes = [noted.group(1)]
        if len(sizes) == 1:
            return tables.units[sizes[0]]
    return unit


def _measured_unit(tables: Tables, raw_unit: Any, notes: str) -> tuple[Optional[Unit], str]:
    """A can may state its net weight in the unit or at the start of the notes."""
    unit = tables.unit(raw_unit if raw_unit is not None else "")
    if unit and unit.name == "can" and notes:
        size, _, rest = notes.partition(",")
        if weighed := tables.unit(f"can ({size.strip()})"):
            return weighed, rest.strip()
    return unit, notes


def _portion_basis(food: Food, unit: Unit) -> Optional[str]:
    if unit.kind == "count":
        return food.portions_from.get(unit.name)
    if unit.kind == "volume" and unit.name not in food.volume_grams:
        return food.grams_per_ml_from
    return None


def _line(
    tables: Tables, ingredient: Mapping[str, Any], servings: int, limits: set[str]
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, str]]]:
    """One ingredient as a counted line, or the reason it cannot be counted."""
    name = str(ingredient.get("name", "") or "").strip()
    if tables.is_not_food(name):
        return {"name": name, "grams": 0.0}, None
    notes = str(ingredient.get("notes") or "").strip().lower()
    said = f"{name.lower()} {notes}"
    base = tables.match(name)
    if base is None:
        words = tables.normalise(name).split()
        if words and words[0] in _SIZE_WORDS:
            base = tables.match(" ".join(words[1:]))  # "small yellow onion" is an onion
    if base is None:
        return None, _skip("ingredient_unmatched", name)
    amount = _amount(ingredient.get("amount"))
    if amount is None:
        return None, _skip("amount_unparseable", name, repr(ingredient.get("amount")))
    raw_unit = ingredient.get("units", "")
    unit, notes = _measured_unit(tables, raw_unit, notes)
    if unit is None:
        return None, _skip("unit_unknown", name, str(raw_unit))
    match, share, problem = _refine(tables, name, notes, base, unit, limits)
    if match is None:
        return None, _skip(problem or "ingredient_unmatched", name)
    food = match.food
    if unit.kind == "count" or unit.is_can:
        unit = _count_unit(tables, food, unit, name, notes)
    id_key = "source_id" if food.data_type == "supplemental" else "fdc_id"
    line: dict[str, Any] = {"name": name, "food": food.key, id_key: food.fdc_id}
    if food.per_100ml is not None:
        if unit.kind != "volume":
            return None, _skip("unit_not_convertible", name, str(raw_unit))
        scale = unit.factor
        if food.cup_ml and unit.name in {"cup", "tbsp", "tsp"}:
            scale = food.cup_ml / {"cup": 1, "tbsp": 16, "tsp": 48}[unit.name]
        line["ml"] = amount * scale
    elif unit.kind == "vague":
        counted = _vague(tables, food, amount, unit, servings)
        if counted is None:
            return None, _skip("amount_vague", name, str(raw_unit))
        line["grams"], line["note"] = counted
    else:
        grams = _grams(food, amount, unit)
        if grams is None:
            return None, _skip("unit_not_convertible", name, str(raw_unit))
        if share != 1.0:
            # A can's listed weight includes the liquid that was poured away.
            grams *= share
            line["note"] = f"counted as {grams:.0f} g drained for the nutrition figures"
        grams, note = _adjust_measure(tables, food, grams, notes)
        if grams is None:
            return None, _skip("portion_unverified", name)
        if note:
            line["note"] = note
        line["grams"] = grams
        if (
            food.group == "oil"
            and grams >= FRYING_OIL_MIN_GRAMS
            and any(word in said for word in _FRYING_WORDS)
        ):
            line["grams"] = grams * _FRYING_OIL_SHARE
            line["note"] = "assumed 10% of the listed frying oil was absorbed"
    if _BOILING_LIQUID.match(notes) and (
        food.key in _BOILING_LIQUID_FOODS or food.group in _BOILING_SEASONING_GROUPS
    ):
        line["ml" if "ml" in line else "grams"] = 0.0
        line["note"] = "assumed none of the boiling or simmering liquid was consumed"
    elif _COOKING_LIQUID.match(notes) and food.key != "water":
        return None, _skip("cooking_liquid", name, f"{amount:g} {raw_unit}")
    elif _PART_USED.search(notes) and food.key != "water":
        return None, _skip("part_used", name, f"{amount:g} {raw_unit}")
    if match.stand_in:
        line["stand_in"] = food.label
    if portion := _portion_basis(food, unit):
        line["portion"] = portion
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
    limits = restrictions(data)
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
            line, reason = _line(tables, ingredient, servings or 1, limits)
            if reason is not None:
                reasons.append(reason)
            elif line is not None:
                lines.append({"group": str(group_name), "index": index, **line})
    if not seen or (not reasons and not any(line.get("grams") or line.get("ml") for line in lines)):
        reasons.append(_skip("no_ingredients"))
    if reasons or servings is None:
        return {"status": "skipped", "reasons": reasons}

    totals: dict[str, Optional[float]] = {nutrient: 0.0 for nutrient in NUTRIENTS}
    used: dict[str, Food] = {}
    for line in lines:
        quantity = line.get("grams") or line.get("ml")
        if not quantity or "food" not in line:
            continue
        food = tables.foods[line["food"]]
        used[food.key] = food
        nutrients = food.per_100ml if "ml" in line and food.per_100ml else food.per_100g
        for nutrient in NUTRIENTS:
            value = nutrients.get(nutrient)
            if value is None and nutrient == "saturated_fat_g" and nutrients.get("fat_g") == 0:
                value = 0.0  # no fat at all, so no saturated fat
            running = totals[nutrient]
            if value is None or running is None:
                totals[nutrient] = None
            else:
                totals[nutrient] = running + quantity / 100.0 * value
    per_serving = {
        nutrient: round(total / servings, 4)
        for nutrient, total in totals.items()
        if total is not None
    }
    for line in lines:
        unit_key = "ml" if "ml" in line else "grams"
        line[unit_key] = round(line[unit_key], 3)
    return {
        "status": "ok",
        "servings": servings,
        "per_serving": per_serving,
        "lines": lines,
        "sources": sorted({food.dataset for food in used.values()}),
    }
