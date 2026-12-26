"""Resolve open calculation choices without changing the ingredient list."""

import re
from typing import Any, Mapping, Optional

from services.nutrition.preparation import only_cuts
from services.nutrition.tables import Match, Tables, Unit, normalise_name

_RESTRICTIONS = {
    "gluten free": re.compile(r"\b(?:(?:gluten|wheat) free|gf|(?:no|without) (?:gluten|wheat))\b"),
    "soy free": re.compile(r"\b(?:soy free|no soy|without soy)\b"),
    "nut free": re.compile(r"\b(?:(?:nut|almond) free|(?:no|without) (?:nuts|almonds?))\b"),
}
_GLUTEN = {
    "soy_sauce",
    "soy_sauce_low_sodium",
    "dark_soy_sauce",
    "vegan_worcestershire",
    "oyster_sauce",
    "panko",
    "bread_crumbs",
    "burger_buns",
    "couscous_dry",
    "pearl_couscous",
    "rye_bread",
    "beer",
    "beer_light",
    "na_beer",
    "vegan_deli_slices",
    "meatless_sausage",
    "meatless_frankfurter",
    "gnocchi",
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
    "oil_mayo",
    "vegan_ricotta",
    "vegan_cream_cheese",
    "vegan_marshmallows",
    "vegan_mini_marshmallows",
    "vegan_deli_slices",
    "meatless_sausage",
    "meatless_frankfurter",
    "sour_cream_imitation",
    "shortening",
    "chocolate_chips",
    "seitan",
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
_TAMARI_OPTION = {"use tamari if gluten free", "use tamari for gluten free"}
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
    "nut free without no of choice cold chilled hot lukewarm warmed".split()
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


def _affirmative(description: str, match: re.Match[str]) -> bool:
    before = description[: match.start()]
    after = description[match.end() :]
    if before.endswith(("for a ", "for an ")) and after.startswith((" version ", " variation ")):
        return False
    return not before.endswith(
        ("not ", "isn't ", "make it ", "make this ", "be made ", "easily made ", "adapted to be ")
    ) and not after.startswith((" option is to ", " if ", " by swapping "))


def restrictions(data: Mapping[str, Any]) -> set[str]:
    """Only dietary flags, not unrelated changes to prose, affect the cache key."""

    def words(value: Any) -> str:
        return normalise_name(str(value or "").replace("(", " ").replace(")", " "))

    labels = f"{words(data.get('tags'))} {words(data.get('name'))}"
    description = words(data.get("description")) + " "
    limits = set()
    for key, pattern in _RESTRICTIONS.items():
        if pattern.search(labels) or any(
            _affirmative(description, m) for m in pattern.finditer(description)
        ):
            limits.add(key)
    return limits


def _sauce(key: str, plain: str, detail: str, gluten_free: bool) -> Optional[str]:
    """Keep the named sauce unless the recipe offers another branch."""
    if detail in _TAMARI_OPTION:
        return "tamari_reduced" if gluten_free and key != "tamari" else key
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
    words = set(detail.split())
    if not all(word.isdigit() or word in _MILK_ROLES for word in words):
        return None
    allowed = {base.food.key}
    noted = {kind + "_milk" for kind in words & {"soy", "almond", "oat"}}
    excluded = words & {"no", "without", "free"}
    if base.stand_in:
        named = {kind + "_milk" for kind in plain.split() if kind in ("soy", "almond", "oat")}
        allowed = named or (noted if not excluded else set()) or allowed
    if excluded:
        allowed -= noted
    elif words & {"only", "preferred"}:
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


def _pickles(name: str, detail: str, unit: Unit) -> Optional[str]:
    words = set(detail.split())
    if words - {"thinly", "finely", "roughly", "coarsely", "sliced", "chopped", "diced"}:
        return None
    if "sliced" in words or unit.name == "slice" or "sliced" in normalise_name(name).split():
        return None if words & {"chopped", "diced"} else "dill_pickles_sliced"
    return "dill_pickles"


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
        } and not only_cuts(
            detail, {"drained", "pressed", "crumbled", "lightly", "well", "patted", "dry"}
        ):
            return None
    elif key == "baking_powder" and detail == "sodium aluminum sulfate":
        selected = "baking_powder_sulfate"
    elif key == "brown_sugar" and detail in {"unpacked", "loose", "not packed"}:
        selected = None if "packed" in plain.split() else "brown_sugar_loose"
    elif key == "dill_pickles":
        selected = _pickles(name, detail, unit)
    elif key in _BREAD:
        selected = _bread(base, detail)
    elif key in {"vegetable_oil", "canola_oil"} and detail:
        selected = _oil(key, plain, detail)
    elif key == "capers" and "brine" in detail.split():
        return None
    elif detail and key in _NOTES and detail not in _NOTES[key]:
        if key != "vegan_butter" or not only_cuts(detail, {"cold", "chilled", "softened"}):
            return None
    if not selected or ("soy free" in limits and selected in _SOY):
        return None
    conditional = (
        detail in _TAMARI_OPTION
        or detail == "use gluten free if necessary"
        or detail.startswith("can substitute with ")
    )
    if selected in _GLUTEN and (
        "gluten free" in limits or (_RESTRICTIONS["gluten free"].search(detail) and not conditional)
    ):
        return None
    return Match(tables.foods[selected], True) if selected != key else base
