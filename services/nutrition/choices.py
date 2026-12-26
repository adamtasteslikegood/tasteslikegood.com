"""Resolve open calculation choices without changing the ingredient list."""

import re
from typing import Any, Mapping, Optional

from services.nutrition.tables import Match, Tables, Unit, normalise_name

_RESTRICTIONS = {
    "gluten free": re.compile(r"\b(?:(?:gluten|wheat) free|gf|(?:no|without) (?:gluten|wheat))\b"),
    "soy free": re.compile(r"\b(?:soy free|no soy|without soy)\b"),
    "nut free": re.compile(r"\b(?:(?:nut|almond) free|(?:no|without) (?:nuts|almonds?))\b"),
}
_WHEAT = {
    "soy_sauce",
    "soy_sauce_low_sodium",
    "dark_soy_sauce",
    "vegan_worcestershire",
    "oyster_sauce",
    "panko",
    "pearl_couscous",
    "white_bread",
    "white_bread_trimmed",
    "whole_wheat_bread",
    "sourdough_bread",
    "pasta_dry",
    "pasta_cooked",
    "lasagna_noodles",
    "flour",
    "whole_wheat_flour",
    "vital_wheat_gluten",
    "wheat_bran",
    "seitan",
    "flour_tortillas",
}
SAUCES = {"soy_sauce", "soy_sauce_low_sodium", "dark_soy_sauce", "tamari", "tamari_reduced"}
_SOY = SAUCES | {
    "vegan_mayo",
    "soy_milk",
    "tofu_firm",
    "tofu_firm_nigari",
    "tofu_extra_firm",
    "tofu_silken",
    "tempeh",
    "vegetable_oil",
    "oyster_sauce",
    "vegan_worcestershire",
    "dark_chocolate_chips",
    "vegan_butter",
}
_LOW = {"low sodium", "reduced sodium", "lower sodium"}
_SAUCE_ROLES = {
    "divided",
    "tbsp",
    "tsp",
    "for",
    "the",
    "and",
    "seitan",
    "sauce",
    "gravy",
    "dough",
    "marinade",
    "marinades",
    "deep",
    "color",
    "caramel",
    "flavor",
    "dipping",
    "dressing",
}
_MILK_ROLES = set(
    "almond oat soy milk plain unsweetened non dairy e g or and any such as like only preferred "
    "works well yields a creamier texture at room temperature warm about f for the batter gravy "
    "used vegan buttermilk dredge potatoes divided cup cups breading waffle "
    "nut free without no of choice".split()
)
_BREAD = {"white_bread", "sourdough_bread", "whole_wheat_bread"}
_BREAD_OPTIONS = set(
    "your favorite vegan bread sourdough or whole grain wheat white hearty recommended "
    "lightly toasted only sandwich sliced".split()
)
_OIL_OPTIONS = set(
    "e g or canola vegetable soybean sunflower grapeseed peanut oil neutral for shallow deep "
    "pan frying use a with high smoke point like such as cooking".split()
)
_NOTES = {
    "baking_powder": {
        "divided",
        "for the waffle batter",
        "ensures maximum fluffiness",
        "straight phosphate",
    },
    "panko": {"ensure they are vegan", "for extra crunch", "vegan", "plain"},
    "liquid_smoke": {"hickory", "hickory or mesquite flavor"},
    "oyster_sauce": {
        "mushroom sauce",
        "mushroom sauce or vegetarian stir fry sauce",
        "vegan oyster sauce alternative",
    },
    "vegan_worcestershire": {"ensure it is vegan anchovy free", "vegan", "anchovy free"},
    "popcorn_kernels": {"unpopped", "divided", "divided into 1 2 cup portions for each batch"},
    "vegan_mayo": {
        "tofu based",
        "made with tofu",
        "divided",
        "divided use",
        "or to taste",
        "for assembling",
        "for the dipping sauce",
        "for spreading",
        "divided for spreading",
        "can substitute with plain unsweetened vegan yogurt",
    },
    "brown_sugar": {"packed", "lightly packed", "firmly packed"},
    "dill_pickles": {"chopped", "diced", "finely chopped"},
    "sweet_relish": {"sweet", "sweet pickle relish"},
    "dark_chocolate_chips": {"melted", "70% cacao", "optional", "optional for extra richness"},
    "taco_shells": {"use as preferred for tacos or burritos", "warmed", "baked", "corn"},
    "pineapple_juice": {"unsweetened", "canned"},
    "coconut_cream": {"shaken", "well shaken"},
    "vegan_butter": {
        "melted",
        "softened",
        "softened at room temperature",
        "melted and slightly cooled",
        "melted for the waffle batter",
        "softened or substitute with vegan mayonnaise",
        "divided",
        "divided 1 3 cup cold the rest melted",
        "4 tbsp for potatoes 2 tbsp for gravy",
        "melted can substitute with coconut oil",
        "for extra richness and flavor",
        "for extra crispiness and rich flavor",
        "earth balance original",
        "earth balance original buttery spread",
    },
}


def restrictions(data: Mapping[str, Any]) -> set[str]:
    """Only dietary flags, not unrelated changes to prose, affect the cache key."""
    text = " ".join(str(data.get(key) or "") for key in ("tags", "name", "description"))
    words = normalise_name(text.replace("(", " ").replace(")", " "))
    return {key for key, pattern in _RESTRICTIONS.items() if pattern.search(words)}


def _sauce(key: str, plain: str, detail: str, gluten_free: bool) -> Optional[str]:
    """Keep the named sauce unless the recipe offers another branch."""
    if detail == "use tamari if gluten free" and not gluten_free:
        return key
    if detail in {"use tamari if gluten free", "use tamari for gluten free"}:
        return "tamari_reduced"
    if key == "dark_soy_sauce":
        return key if set(detail.split()) <= _SAUCE_ROLES else None
    has_tamari = "tamari" in plain
    has_shoyu = "soy sauce" in plain
    low = any(phrase in plain for phrase in _LOW) or detail in _LOW
    regular = detail in {"regular", "regular sodium"}
    if detail in {"or soy sauce", "or low sodium soy sauce"} and has_tamari:
        has_shoyu = True
    elif detail == "or tamari" and has_shoyu:
        has_tamari = True
    elif detail in {"tamari", "tamari only", "use tamari"} and has_tamari:
        has_shoyu = False
    elif detail in {"regular soy sauce", "soy sauce only"} and has_shoyu:
        has_tamari = False
        regular = True
    elif detail in {"gluten free", "wheat free", "without wheat", "no wheat", "gf"}:
        gluten_free = True
    elif not (
        regular or detail in _LOW or all(w.isdigit() or w in _SAUCE_ROLES for w in detail.split())
    ):
        return None
    if regular and low:
        return None
    if gluten_free or _RESTRICTIONS["gluten free"].search(plain) or not has_shoyu:
        if not has_tamari:
            return None
        return "tamari_reduced" if low or (has_shoyu and not regular) else "tamari"
    return "soy_sauce_low_sodium" if low or (has_tamari and not regular) else "soy_sauce"


def _milk(base: Match, plain: str, detail: str, limits: set[str]) -> Optional[str]:
    if not all(word.isdigit() or word in _MILK_ROLES for word in detail.split()):
        return None
    allowed = {base.food.key}
    if base.stand_in:
        named = {kind + "_milk" for kind in plain.split() if kind in ("soy", "almond", "oat")}
        noted = {kind + "_milk" for kind in detail.split() if kind in ("soy", "almond", "oat")}
        allowed = named or noted or allowed
        if "only" in detail.split():
            allowed &= noted
    if "soy free" in limits:
        allowed.discard("soy_milk")
    if "nut free" in limits:
        allowed.discard("almond_milk")
    return next((k for k in ("soy_milk", "almond_milk", "oat_milk") if k in allowed), None)


def _bread(base: Match, detail: str) -> Optional[str]:
    key = base.food.key
    if "crust" in detail:
        if key == "white_bread" and detail in {"crust removed", "crusts removed"}:
            return "white_bread_trimmed"
        return None
    if base.stand_in:
        if not set(detail.split()) <= _BREAD_OPTIONS:
            return None
        if detail in {"sourdough", "sourdough only", "sourdough bread"}:
            return "sourdough_bread"
        if "whole grain" in detail or "whole wheat" in detail:
            return "whole_wheat_bread"
    return key


def _oil(key: str, plain: str, detail: str) -> Optional[str]:
    words = set(detail.split())
    if plain == "soybean oil":
        return key
    if not words & {
        "canola",
        "soybean",
        "sunflower",
        "grapeseed",
        "peanut",
        "olive",
        "corn",
        "coconut",
        "avocado",
    }:
        return key
    if not words <= _OIL_OPTIONS:
        return None
    if "canola" in words:
        return "canola_oil"
    if "soybean" in words:
        return "vegetable_oil"
    return None


def choose(
    tables: Tables, base: Match, name: str, detail: str, unit: Unit, limits: set[str]
) -> Optional[Match]:
    """Use an affirmative variant and its own portions, or decline the line."""
    plain = tables.normalise(name)
    key = base.food.key
    selected: Optional[str] = key
    if key in SAUCES:
        selected = _sauce(key, plain, detail, "gluten free" in limits)
    elif key in {"soy_milk", "almond_milk", "oat_milk"}:
        selected = _milk(base, plain, detail, limits | restrictions({"name": detail}))
    elif key == "vegan_mayo" and detail in {"oil based", "oil based vegan mayonnaise"}:
        selected = "oil_mayo"
    elif key == "taco_shells" and base.stand_in and detail in {"flour only", "flour tortillas"}:
        selected = "flour_tortillas"
    elif key == "tofu_firm":
        if detail == "calcium sulfate and nigari":
            selected = "tofu_firm_nigari"
        elif detail not in {
            "calcium sulfate",
            "not drained",
            "drained but not pressed",
        } and not set(detail.split()) <= {
            "drained",
            "pressed",
            "crumbled",
            "lightly",
            "roughly",
            "and",
            "cut",
            "into",
            "cubes",
            "diced",
            "sliced",
            "cubed",
            "well",
            "patted",
            "dry",
        }:
            return None
    elif key == "baking_powder" and detail == "sodium aluminum sulfate":
        selected = "baking_powder_sulfate"
    elif key == "brown_sugar" and detail in {"unpacked", "loose", "not packed"}:
        selected = None if "packed" in plain.split() else "brown_sugar_loose"
    elif key == "dill_pickles" and (
        detail == "sliced"
        or (not detail and (unit.name == "slice" or "sliced" in normalise_name(name).split()))
    ):
        selected = "dill_pickles_sliced"
    elif key in _BREAD:
        selected = _bread(base, detail)
    elif key in {"vegetable_oil", "canola_oil"} and detail:
        selected = _oil(key, plain, detail)
    elif key == "capers" and "brine" in detail.split():
        return None
    elif detail and key in _NOTES and detail not in _NOTES[key]:
        return None
    if not selected or ("soy free" in limits and selected in _SOY):
        return None
    conditional = detail in {
        "use tamari if gluten free",
        "use gluten free if necessary",
    } or detail.startswith("can substitute with ")
    if selected in _WHEAT and (
        "gluten free" in limits or (_RESTRICTIONS["gluten free"].search(detail) and not conditional)
    ):
        return None
    return Match(tables.foods[selected], True) if selected != key else base
