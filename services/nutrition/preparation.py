"""Resolve preparation-sensitive foods from complete, affirmative measurements."""

import re
from typing import Optional

from services.nutrition.tables import Match, Tables, Unit, normalise_name


def qualifiers(name: str, notes: str) -> str:
    """Include bracketed qualifications that the ordinary alias lookup removes."""
    parts = [*re.findall(r"\(([^)]*)\)", name), notes]
    return normalise_name(" ".join(parts).replace("(", " ").replace(")", " "))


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
    "drained rinsed and chopped",
    "rinsed drained and patted very dry",
    "drained and coarsely chopped",
    "drained and roughly chopped",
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


def resolve_preparation(
    tables: Tables, base: Match, plain: str, detail: str, unit: Unit
) -> tuple[Optional[Match], float, Optional[str]]:
    """A food and edible share, never a state inferred from a word inside free text."""
    food = base.food
    state = food.preparation
    portion = food.portion_state.get(unit.kind)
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
        if detail in _WHOLE:
            return base, 1, None
        contents = detail.removeprefix("1 can ").removeprefix("canned ")
        if contents in _DRAINED:
            share = 1.0
            if unit.kind == "weight":
                can_weight = detail.startswith("1 can ") or unit.name.startswith("can (")
                if food.drained_share is None or not can_weight:
                    return None, 1, "drained_weight"
                share = food.drained_share
            if not food.drained_food:
                return None, 1, "drained_weight"
            return Match(tables.foods[food.drained_food], True), share, None
    elif state == "drained" or portion == "drained":
        if portion == "drained" and detail in {"drained but not rinsed", "not chopped"}:
            return base, 1, None
        if not detail or detail in _DRAINED:
            return base, 1, None
    elif state == "raw":
        if not detail or detail in {"raw", "fresh", "peeled and cut into fries"}:
            return base, 1, None
        if food.key == "pineapple" and plain in {"pineapple chunks", "pineapple"}:
            if detail in {"drained", "canned in juice drained", "canned drained"}:
                return Match(tables.foods["pineapple_canned"], True), 1, None
    else:
        return base, 1, None
    return None, 1, "state_negated"
