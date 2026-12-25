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

# A word in the notes, or in brackets in the name, that names a more specific
# food: "vegetable broth (low-sodium)" is looked up as "low sodium vegetable
# broth" first. With no such entry the plain name stands, except for the two
# sodium words: the salted food's figures are not the low-sodium food's.
_QUALIFIERS = (
    ("low sodium", re.compile(r"\b(?:low|reduced|lower)[- ]sodium\b")),
    ("unsalted", re.compile(r"\b(?:unsalted|no salt added)\b")),
    ("canned", re.compile(r"\bcanned\b")),
    ("drained", re.compile(r"\b(?:drained|rinsed)\b")),
    ("cooked", re.compile(r"\b(?:pre-?)?cooked\b")),
)
# Notes that say only part of the listed amount ends up in the dish.
_PART_USED = re.compile(r"\b(?:scoop(?:ed)? out|discard\w*)\b")
_SODIUM_QUALIFIERS = ("low sodium", "unsalted")
_COOKED = re.compile(r"\b(?:pre-?)?cooked\b")
_DRAINED = re.compile(r"\b(?:drain(?:ed)?|rinsed?)\b")
# A note that rules draining, rinsing or cooking out ("not drained", "don't
# rinse or drain", "not cooked through", "undrained") does not say which food
# to count, so the recipe emits nothing. A negation reaches every such word
# after it in its clause; a clause ends at a comma, a bracket or "but".
_STATE = re.compile(
    r"\b(?:drain(?:ed|ing|s)?|rins(?:e|ed|es|ing)"
    r"|(?:pre-?)?cook(?:ed|s|ing(?! (?:spray|oil|liquid|water|wine|sherry|time)\b))?)\b"
)
_NEGATOR = re.compile(
    r"\b(?:not?|non|neither|nor|cannot|never|without|instead of|rather than|skip\w*|omit\w*"
    r"|(?:do|does|did|is|are|was|were|wo|ca|should|must|need)n'?t)\b"
)
_UN_STATE = re.compile(r"\bun-?(?:drained|rinsed)\b")
_APOSTROPHES = re.compile("[\u2018\u2019\u02bc\u00b4`]")
_CLAUSE = re.compile(r"[,;:.()\[\]]|\bbut\b")
# The one reading that is declared: a canned food whose whole note is one of
# these is kept with its liquid, and the map's canned entry is the whole can.
_WET = r"(?:drain(?:ed)?|rinsed?)"
_KEPT_LIQUID = re.compile(
    rf"(?:(?:do not|don't|not) {_WET}(?: (?:or|and) {_WET})?|undrained)"
    r"(?:, with (?:their|the|its) liquid)?"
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
    "state_negated": "a note says not to drain, rinse or cook it: the food to count is unclear",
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


def _plain(text: str) -> str:
    """Text with one kind of apostrophe and single spaces."""
    return " ".join(_APOSTROPHES.sub("'", text).split())


def _rules_out_a_state(text: str) -> bool:
    """True when the text says not to drain, rinse or cook, in any wording."""
    for clause in _CLAUSE.split(_plain(text)):
        if _UN_STATE.search(clause):
            return True
        negator = _NEGATOR.search(clause)
        if negator is not None and _STATE.search(clause, negator.end()):
            return True
    return False


def _refine(
    tables: Tables, name: str, said: str, base: Match, unit: Unit
) -> tuple[Optional[Match], Optional[float], Optional[str]]:
    """The food the line's own words narrow it to, and the share of a listed weight eaten.

    ``said`` is the name and the notes. Returns ``(None, None, reason)`` when the
    words rule the mapped food out and nothing declared takes its place.
    """
    food = base.food
    # The name and the notes are read apart: a "not" in one never reaches the other.
    low_name = name.lower()
    notes = _plain(said[len(low_name) :]).strip(" .!")
    kept_liquid = False
    if _rules_out_a_state(low_name) or _rules_out_a_state(notes):
        kept_liquid = (
            food.canned
            and _STATE.search(low_name) is None
            and _KEPT_LIQUID.fullmatch(notes) is not None
        )
        if not kept_liquid:
            return None, None, "state_negated"
    if food.canned and not kept_liquid and _DRAINED.search(said):
        if any(
            qualifier in _SODIUM_QUALIFIERS and pattern.search(said)
            for qualifier, pattern in _QUALIFIERS
        ):
            return None, None, "sodium_variant"
        by_weight = unit.kind == "weight"
        if food.drained_food is None or (by_weight and food.drained_share is None):
            return None, None, "drained_weight"
        drained = Match(tables.foods[food.drained_food], base.stand_in)
        return drained, (food.drained_share if by_weight else 1.0), None
    plain = tables.normalise(name)
    for qualifier, pattern in _QUALIFIERS:
        if not pattern.search(said) or qualifier in plain:
            continue
        if qualifier == "drained" and kept_liquid:
            continue  # the can with its liquid is the mapped food
        found = tables.match(f"{qualifier} {name}")
        if found is not None:
            return found, 1.0, None
        if qualifier in _SODIUM_QUALIFIERS:
            return None, None, "sodium_variant"  # the salted food would overstate sodium
    if food.dry and _COOKED.search(said):
        return None, None, "cooked_or_dry"
    return base, 1.0, None


def _line(
    tables: Tables, ingredient: Mapping[str, Any], servings: int
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, str]]]:
    """One ingredient as a counted line, or the reason it cannot be counted."""
    name = str(ingredient.get("name", "") or "").strip()
    if tables.is_not_food(name):
        return {"name": name, "grams": 0.0}, None
    said = f"{name} {ingredient.get('notes') or ''}".lower()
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
    unit = tables.unit(raw_unit if raw_unit is not None else "")
    if unit is None:
        return None, _skip("unit_unknown", name, str(raw_unit))
    match, share, problem = _refine(tables, name, said, base, unit)
    if match is None or share is None:
        return None, _skip(problem or "ingredient_unmatched", name)
    food = match.food
    if unit.kind == "count" and unit.name == "each":
        # "2 qty Large yellow onions" are two large onions, not two medium ones.
        sizes = [word for word in _SIZE_WORDS if word in tables.normalise(name).split()]
        noted = _SIZE_IN_NOTES.match(str(ingredient.get("notes") or "").lower())
        if not sizes and noted:
            sizes = [noted.group(1)]
        if len(sizes) == 1:
            unit = tables.units[sizes[0]]
    if unit.kind == "count" and food.group == "oil" and "spray" in tables.normalise(name).split():
        # "1 can of olive oil spray" is cooking spray, not a can of oil.
        unit = tables.units["spray"]
    id_key = "source_id" if food.data_type == "supplemental" else "fdc_id"
    line: dict[str, Any] = {"name": name, "food": food.key, id_key: food.fdc_id}
    if food.per_100ml is not None:
        if unit.kind != "volume":
            return None, _skip("unit_not_convertible", name, str(raw_unit))
        line["ml"] = amount * (food.cup_ml if unit.name == "cup" and food.cup_ml else unit.factor)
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
        line["grams"] = grams
        if (
            food.group == "oil"
            and grams >= FRYING_OIL_MIN_GRAMS
            and any(word in said for word in _FRYING_WORDS)
        ):
            line["grams"] = grams * _FRYING_OIL_SHARE
            line["note"] = "assumed 10% of the listed frying oil was absorbed"
    notes = str(ingredient.get("notes") or "").lower()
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
