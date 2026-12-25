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
import unicodedata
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
_UNDRAINED = re.compile(r"\b(?:undrained|(?:not|don't|without) (?:drain|rins)\w*)\b")
# "not drained", "not rinsed", "not cooked through": the line rules a state out,
# or half in. Where that state decides the food or its weight, nothing is emitted.
_NEGATED_STATE = re.compile(
    r"(?:\b(?:not|never)|n['’]t)\s+(?:\w+\s+){0,2}?(?:pre-?)?(drained|rinsed|cooked)\b"
)
_CANNED = re.compile(r"\bcanned\b")

# The wider reading of a ruled-out state (KAN-424). It only ever withholds: a line
# the reading above counts is checked once more, and when its words rule out
# draining, rinsing or cooking while the food counted is the drained, rinsed or
# cooked one, nothing is emitted. It never chooses a food or a weight.
_REACH = 5  # a negation governs a state word at most four plain words later
_CLAUSE_END = re.compile(r"([^\w\s'/&-]|\s-+\s|--+)")
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_STATE_WORD = re.compile(
    r"(?P<un>un|non)?(?:pre)?(?:(?P<drained>drain(?:ed|ing|s)?)|(?P<rinsed>rins(?:e|ed|es|ing))"
    r"|(?P<cooked>cooked))"
)
_APOSTROPHES = "\u2018\u2019\u201b\u02bc\u02b9\u2032\u0060\u00b4"
_HYPHENS = "\u2010\u2011\u2012\u2013\u2212\ufe63"
_INVISIBLE = "\u00ad\u200b\u200c\u200d\u2060\ufeff"
_EMPHASIS = '*_~"\u201c\u201d'
_SAME_WORDS = str.maketrans(
    {**dict.fromkeys(_APOSTROPHES, "'"), **dict.fromkeys(_HYPHENS, "-")}
    | dict.fromkeys(_INVISIBLE + _EMPHASIS, "")
)
_NEGATIONS = frozenset(
    "not never neither nor cannot cant dont doesnt didnt isnt arent wasnt werent hasnt havent "
    "hadnt wont wouldnt shouldnt couldnt mustnt neednt".split()
)
# These rule a state out ("skip rinsing"), and after a negation make it positive
# again ("don't skip rinsing"), as "don't forget to drain" and "not only drained" are.
_AVOIDANCES = frozenset("without avoid avoiding skip skipping omit omitting".split())
_POSITIVE_AFTER_NEGATION = frozenset("forget forgetting fail neglect only just".split())
_LIST_WORDS = frozenset({"or", "and", "nor", "pre"})


def _same_words(text: str) -> str:
    """Lower case, with typographic apostrophes and hyphens as the plain ones."""
    text = unicodedata.normalize("NFKD", text.translate(_SAME_WORDS)).translate(_SAME_WORDS)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def _ruled_out(text: str) -> set[str]:
    """The states (drained, rinsed, cooked) one field's words rule out.

    A negation reaches the next state word in its own clause and the ones
    joined to that by "or", "and" or "nor": "not rinsed or cooked" rules out
    both. A comma ends a clause, except before more of the same list ("not
    rinsed, drained or cooked" rules out all three) and after a negation left
    hanging ("do not, under any circumstances, drain").
    """
    found: set[str] = set()
    parts = _CLAUSE_END.split(_same_words(text))
    listing, reach, hanging = False, 0, False
    for at_clause in range(0, len(parts), 2):
        words = _WORD.findall(parts[at_clause])
        listing = (
            listing
            and parts[at_clause - 1] == ","
            and all(_STATE_WORD.fullmatch(word) or word in _LIST_WORDS for word in words)
        )
        carried = hanging and parts[at_clause - 1] in (",", "(", ")")
        reach = reach if carried else 0
        negation_at = -1 if carried else None  # the word in this clause that opened the reach
        for at, word in enumerate(words):
            state = _STATE_WORD.fullmatch(word)
            if state is not None:
                attached = state.group("un") or (at > 0 and words[at - 1] in ("un", "non"))
                if attached or reach > 0 or listing:
                    found.add(state.lastgroup or "")
                listing = reach > 0 or listing
                reach = 0
                continue
            if listing and word in _LIST_WORDS:
                continue
            listing = False
            following = words[at + 1] if at + 1 < len(words) else ""
            before = reach
            if word == "not" and not following and at > 0 and words[at - 1] == "or":
                pass  # "drained or not": either way
            elif word in _NEGATIONS or word.endswith("n't"):
                reach = _REACH
            elif following == "t" and word.endswith("n"):  # "don t": the apostrophe was lost
                reach = _REACH + 1
            elif word in _POSITIVE_AFTER_NEGATION:
                reach = 0
            elif word in _AVOIDANCES:
                reach = 0 if reach > 0 else _REACH
            elif (word, following) in (("instead", "of"), ("rather", "than")):
                reach = _REACH
            elif word == "no" and (following == "need" or _STATE_WORD.fullmatch(following)):
                reach = _REACH
            elif word == "but":
                reach = 0
            elif reach > 0 and word != "pre":
                reach -= 1
            if reach > before:
                negation_at = at
        # "do not, under any circumstances, drain": a negation that ends its clause,
        # or one carried in and not yet used, still governs what follows the comma.
        hanging = reach > 0 and negation_at in (-1, len(words) - 1)
    return found


def _record_says(food: Food, state: str) -> bool:
    """Whether the food's own record is in that state, or its weight was taken drained."""
    sources = [food.label, food.description]
    if state != "cooked":  # a cup of drained beans may borrow the cooked beans' weight
        sources += [food.grams_per_ml_from or "", *food.portions_from.values()]
    return re.search(rf"\b{state}\b", " ".join(sources).lower()) is not None


def _counted_state_ruled_out(name: str, notes: str, base: Food, counted: Food) -> bool:
    """True when the line rules out the very state of the food about to be counted."""
    ruled_out = _ruled_out(name) | _ruled_out(notes)
    undrained = ruled_out & {"drained", "rinsed"}
    if any(_record_says(counted, state) for state in undrained):
        return True
    # "Do not rinse" alone does not say the liquid went in: no whole can on it.
    if counted.canned and undrained == {"rinsed"}:
        return True
    # "Cooked rice, not freshly cooked" is still cooked rice: only a cooked entry
    # that the line's own words switched to is in question.
    return "cooked" in ruled_out and counted.key != base.key and _record_says(counted, "cooked")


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
    "state_negated": "listed as not drained, not rinsed or not cooked: the food counted is unclear",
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


def _refine(
    tables: Tables, name: str, said: str, base: Match, unit: Unit
) -> tuple[Optional[Match], Optional[float], Optional[str]]:
    """The food the line's own words narrow it to, and the share of a listed weight eaten.

    ``said`` is the name and the notes. Returns ``(None, None, reason)`` when the
    words rule the mapped food out and nothing declared takes its place.
    """
    food = base.food
    negated = {found.group(1) for found in _NEGATED_STATE.finditer(said)}
    not_drained = bool(negated & {"drained", "rinsed"})
    if not_drained and (food.canned or _CANNED.search(said)):
        return None, None, "state_negated"
    if food.canned and _DRAINED.search(said) and not _UNDRAINED.search(said):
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
        found = tables.match(f"{qualifier} {name}")
        if found is not None:
            if (qualifier == "drained" and not_drained) or (
                qualifier == "cooked" and "cooked" in negated
            ):
                return None, None, "state_negated"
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
    if _counted_state_ruled_out(name, str(ingredient.get("notes") or ""), base.food, match.food):
        return None, _skip("state_negated", name)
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
