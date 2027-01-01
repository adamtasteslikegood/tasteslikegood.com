"""Resolve preparation-sensitive foods from complete, affirmative measurements."""

import re
from typing import Optional

from services.nutrition.tables import Match, Tables, Unit, normalise_name


def qualifiers(name: str, notes: str) -> str:
    """Include bracketed qualifications that the ordinary alias lookup removes."""
    parts = [*re.findall(r"\(([^)]*)\)", name), notes]
    return normalise_name(" ".join(parts).replace("(", " ").replace(")", " "))


_CUT_WORDS = set(
    "peeled seeded stemmed diced sliced chopped cubed cut minced grated shredded halved "
    "quartered into and thinly finely roughly coarsely uniform bite sized small "
    "medium large size cubes pieces chunks fries slices strips dice".split()
)
_DIMENSION = re.compile(r"\b\d+(?: \d+)? (?:inch|inches|cm)\b")


def only_cuts(detail: str, allowed: set[str]) -> bool:
    """A cut or size does not change the measured food's preparation state."""
    words = set(_DIMENSION.sub("", detail.replace("cut in half", "halved")).split())
    return words <= _CUT_WORDS | allowed


_DRY = {
    "",
    "dry",
    "dried",
    "dry weight",
    "uncooked",
    "raw",
    "for boiling",
    "for simmering",
    "rinsed",
    "not rinsed",
    "do not rinse",
    "skip pre cooking",
    "rinsed well",
    "rinsed thoroughly",
    "rinsed and sorted",
    "dry rinsed and sorted",
}
_COOKED = {
    "cooked",
    "precooked",
    "pre cooked",
    "boiled",
    "cooked and well drained",
    "cooked not rinsed",
    "cooked rather than dry",
}
_DRAINED = {
    "drained",
    "well drained",
    "rinsed",
    "drained and rinsed",
    "rinsed and drained",
    "rinsed and drained well",
    "drained and rinsed not cooked further",
    "drained and rinsed not dried",
    "rinsed drained and patted very dry",
}
_WHOLE = {
    "",
    "canned",
    "with liquid",
    "undrained",
    "undrained with their liquid",
    "do not drain",
    "don't drain",
    "without draining",
    "do not rinse or drain",
    "do not drain or rinse",
}
_DRY_NOTES = {
    "pasta_dry": {
        "vegan egg free",
        "egg free",
        "ensure it is egg free vegan",
        "such as egg free broad ribbon or yolk free pasta",
        "can substitute with angel hair pasta",
        "or any pasta shape of choice",
        "use gluten free if necessary",
    },
    "rice_noodles_dry": {"dry weight wide stick noodles", "pad thai cut"},
    "pearl_couscous": {"also known as pearl couscous"},
    "chickpeas_dry": {"soaked overnight do not use canned"},
    "great_northern_dry": {"rinsed and sorted or cannellini beans"},
}
_COOKED_NOTES = {
    "rice_white_cooked": {"white", "white rice", "not rinsed", "day old not freshly cooked"},
    "rice_parboiled_cooked": {"warmed before serving"},
    "lentils_cooked": {"canned or pre cooked", "drained and rinsed", "rinsed and drained"},
    "pasta_cooked": {"leftover cold pasta works best"},
}


def _drained(detail: str) -> bool:
    return detail in _DRAINED or (
        "drained" in detail.split()
        and only_cuts(detail.removesuffix(" patted dry"), {"drained", "rinsed"})
    )


def _canned(
    tables: Tables, base: Match, detail: str, unit: Unit
) -> tuple[Optional[Match], float, Optional[str]]:
    if detail in _WHOLE or only_cuts(detail, {"canned"}):
        return base, 1, None
    contents = detail.removeprefix("1 can ").removeprefix("canned ")
    if not _drained(contents):
        return None, 1, "state_negated"
    food = base.food
    if not food.drained_food:
        return None, 1, "drained_weight"
    share = 1.0
    if unit.kind == "weight":
        can_weight = detail.startswith("1 can ") or unit.is_can
        if food.drained_share is None or not can_weight:
            return None, 1, "drained_weight"
        share = food.drained_share
    return Match(tables.foods[food.drained_food], True), share, None


def _raw(
    tables: Tables, base: Match, plain: str, detail: str, unit: Unit
) -> tuple[Optional[Match], float, Optional[str]]:
    if unit.is_can or "canned" in detail.split():
        canned = tables.match(f"canned {plain}")
        if canned and canned.food.canned:
            return _canned(tables, canned, detail, unit)
    if unit.is_can:
        return None, 1, "portion_unverified"
    if only_cuts(detail.removesuffix(" optional for heat"), {"raw", "fresh"}):
        return base, 1, None
    if base.food.key == "pineapple" and plain in {"pineapple chunks", "pineapple"}:
        if detail in {"drained", "canned in juice drained", "canned drained"}:
            return Match(tables.foods["pineapple_canned"], True), 1, None
    return None, 1, "state_negated"


def resolve_preparation(
    tables: Tables, base: Match, plain: str, detail: str, unit: Unit
) -> tuple[Optional[Match], float, Optional[str]]:
    """A food and edible share, never a state inferred from a word inside free text."""
    food = base.food
    state = food.preparation
    portion = food.portion_state.get(unit.kind)
    if unit.is_can and (
        state in {"drained", "dry", "cooked"} or "drained" in food.portion_state.values()
    ):
        return None, 1, "portion_unverified"
    if portion == "oven_ready" and "oven ready" not in plain and detail != "oven ready":
        return None, 1, "portion_unverified"
    if state == "dry":
        if detail in _DRY or detail in _DRY_NOTES.get(food.key, set()):
            if not {"dry", "dried", "raw", "uncooked"}.intersection(f"{plain} {detail}".split()):
                return Match(food, True), 1, None
            return base, 1, None
        if detail == "oven ready" and portion == "oven_ready":
            return base, 1, None
        cooked = tables.match(f"cooked {plain}")
        if detail in _COOKED and cooked and cooked.food.preparation == "cooked":
            return cooked, 1, None
        if not cooked and "cooked" in detail.split():
            return None, 1, "cooked_or_dry"
    elif state == "cooked":
        if plain == "cooked rice" and detail in {
            "brown",
            "brown rice",
            "brown or white",
            "brown or white rice",
            "white or brown rice",
        }:
            return Match(tables.foods["rice_brown_cooked"], True), 1, None
        if detail == "" or detail in _COOKED or detail in _COOKED_NOTES.get(food.key, set()):
            return base, 1, None
    elif state == "canned":
        if base.stand_in and not unit.is_can and detail in _COOKED:
            cooked = tables.match(f"cooked {plain}")
            if cooked and cooked.food.preparation == "cooked":
                return cooked, 1, None
        return _canned(tables, base, detail, unit)
    elif state == "drained" or portion == "drained":
        if portion == "drained" and detail in {"drained but not rinsed", "not chopped"}:
            return base, 1, None
        if _drained(detail) or only_cuts(detail, set()):
            return base, 1, None
    elif state == "raw":
        return _raw(tables, base, plain, detail, unit)
    else:
        return base, 1, None
    return None, 1, "state_negated"
