"""Per-serving nutrition from ingredients: the calculation contract (KAN-424).

The three fixture recipes carry expected values worked out by hand from the
pinned FoodData Central figures (the arithmetic is in each fixture's comment),
and every emitted value must be within 1% of them. The fail-closed fixtures
are the charter's three (an unknown ingredient, a vague amount, a missing
yield) plus every other way a line can fail to resolve.
"""

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent))

from services.nutrition import calculator  # noqa: E402
from services.nutrition.calculator import compute, serving_count  # noqa: E402
from services.recipe_nutrition import label_amount  # noqa: E402


def ing(name, amount, units, notes=None):
    line = {"name": name, "amount": amount, "units": units}
    if notes:
        line["notes"] = notes
    return line


def recipe(servings, **groups):
    return {"servings": servings, "ingredients": groups}


# Fixture A: the two pinned Branded records, a cup measure and a spoon measure.
#   nutritional yeast 0.25 cup: Bragg label 2 tbsp = 10 g, so 20 g
#     400 kcal, 50 g protein, 30 g carbohydrate, 20 g fiber, 0 g fat, 200 mg sodium per 100 g
#     -> 80 kcal, 10 protein, 6 carbohydrate, 4 fiber, 0 fat, 40 sodium
#   vegan butter 2 Tbsp: Earth Balance label 1 tbsp = 14 g, so 28 g
#     714 kcal, 78.57 fat, 21.43 saturated, 750 mg sodium per 100 g
#     -> 199.92 kcal, 21.9996 fat, 6.0004 saturated, 210 sodium
#   unsweetened soy milk 1 cup = 243 g (SR Legacy 175215)
#     33 kcal, 2.86 protein, 1.61 fat, 0.206 saturated, 1.74 carbohydrate, 0.5 fiber, 37 sodium
#     -> 80.19 kcal, 6.9498 protein, 3.9123 fat, 0.50058 saturated, 4.2282 carb, 1.215 fiber, 89.91
#   salt 0.5 tsp: 1 tsp = 6 g, so 3 g at 38758 mg sodium per 100 g -> 1162.74 sodium
#   totals 360.11 kcal, 16.9498 protein, 25.9119 fat, 6.50098 saturated, 10.2282 carbohydrate,
#   5.215 fiber, 1502.65 sodium; divided by 2 servings.
#   Sugars are not expected: the Bragg record carries no sugars value.
CHEESE_SAUCE = recipe(
    2,
    wet=[ing("Vegan butter", 2, "Tbsp"), ing("Unsweetened soy milk", 1, "cup")],
    dry=[ing("Nutritional yeast", 0.25, "cup"), ing("Salt", 0.5, "tsp")],
)
CHEESE_SAUCE_PER_SERVING = {
    "kcal": 180.055,
    "protein_g": 8.4749,
    "fat_g": 12.95595,
    "saturated_fat_g": 3.25049,
    "carbohydrate_g": 5.1141,
    "fiber_g": 2.6075,
    "sodium_mg": 751.325,
}

# Fixture B: a weight in ounces, a weight in grams, two counts and a spoon of oil.
#   extra-firm tofu 14 oz = 396.8933 g (SR Legacy 174290: 83 kcal, 9.98 protein, 5.26 fat,
#     0.919 saturated, 1.18 carbohydrate, 1.0 fiber, 0.71 sugars, 4 sodium per 100 g)
#     -> 329.4215 kcal, 39.6100 protein, 20.8766 fat, 3.6474 saturated, 4.6833 carbohydrate,
#        3.9689 fiber, 2.8179 sugars, 15.8757 sodium
#   garlic 2 cloves = 6 g (169230: 149 kcal, 6.36, 0.5, 0.089, 33.06, 2.1, 1.0, 17)
#     -> 8.94 kcal, 0.3816 protein, 0.03 fat, 0.00534 saturated, 1.9836 carb, 0.126, 0.06, 1.02
#   yellow onion 1 medium = 110 g (170000: 40 kcal, 1.1, 0.1, 0.042, 9.34, 1.7, 4.24, 4)
#     -> 44 kcal, 1.21 protein, 0.11 fat, 0.0462 saturated, 10.274 carb, 1.87, 4.664, 4.4
#   olive oil 1 Tbsp = 13.5 g (171413: 884 kcal, 100 fat, 13.808 saturated, 2 sodium)
#     -> 119.34 kcal, 13.5 fat, 1.86408 saturated, 0.27 sodium
#   all-purpose flour 100 g (168894: 364 kcal, 10.33, 0.98, 0.155, 76.31, 2.7, 0.27, 2)
#   totals 865.7015 kcal, 51.5316 protein, 35.4966 fat, 5.7181 saturated, 93.2509 carbohydrate,
#   8.6649 fiber, 7.8119 sugars, 23.5657 sodium; divided by 4 servings.
TOFU_SCRAMBLE = recipe(
    4,
    wet=[ing("Extra-firm tofu", 14, "oz"), ing("Olive oil", 1, "Tbsp")],
    dry=[
        ing("Garlic", 2, "cloves"),
        ing("Yellow onion", 1, "medium"),
        ing("All-purpose flour", 100, "g"),
    ],
)
TOFU_SCRAMBLE_PER_SERVING = {
    "kcal": 216.42536,
    "protein_g": 12.88289,
    "fat_g": 8.87415,
    "saturated_fat_g": 1.42952,
    "carbohydrate_g": 23.31274,
    "fiber_g": 2.16623,
    "sugars_g": 1.95299,
    "sodium_mg": 5.89143,
}

# Fixture C: every vague amount Adam allowed (KAN-424, comment 11618), 4 servings.
#   all-purpose flour 200 g -> 728 kcal, 20.66 protein, 1.96 fat, 0.31 saturated, 152.62 carb,
#     5.4 fiber, 0.54 sugars, 4 sodium
#   salt, 1 pinch -> 1/8 tsp = 0.75 g -> 290.685 sodium
#   sea salt, to taste -> 1/8 tsp per serving = 1/2 tsp = 3 g -> 1162.74 sodium
#   black pepper, 1 pinch -> nothing
#   cooking spray -> 1/2 tsp of soybean oil = 2.25 g (171411: 1 tsp = 4.5 g; 884 kcal, 100 fat,
#     15.65 saturated) -> 19.89 kcal, 2.25 fat, 0.352125 saturated
#   totals 747.89 kcal, 20.66 protein, 4.21 fat, 0.662125 saturated, 152.62 carbohydrate,
#   5.4 fiber, 0.54 sugars, 1457.425 sodium; divided by 4 servings.
FLATBREAD = recipe(
    4,
    dry=[
        ing("All-purpose flour", 200, "g"),
        ing("Salt", 1, "pinch"),
        ing("Sea salt", 1, "to taste"),
        ing("Black pepper", 1, "pinch"),
    ],
    wet=[ing("Neutral cooking oil spray", 1, "spray")],
)
FLATBREAD_PER_SERVING = {
    "kcal": 186.9725,
    "protein_g": 5.165,
    "fat_g": 1.0525,
    "saturated_fat_g": 0.16553,
    "carbohydrate_g": 38.155,
    "fiber_g": 1.35,
    "sugars_g": 0.135,
    "sodium_mg": 364.35625,
}

FIXTURES = [
    pytest.param(CHEESE_SAUCE, CHEESE_SAUCE_PER_SERVING, id="pinned-brands"),
    pytest.param(TOFU_SCRAMBLE, TOFU_SCRAMBLE_PER_SERVING, id="weights-and-counts"),
    pytest.param(FLATBREAD, FLATBREAD_PER_SERVING, id="vague-amounts"),
]


@pytest.mark.parametrize("data, expected", FIXTURES)
def test_nutrition_fixture_matches_hand_computed_values_within_one_percent(data, expected):
    result = compute(data)

    assert result["status"] == "ok"
    assert set(result["per_serving"]) == set(expected)
    for nutrient, value in expected.items():
        assert result["per_serving"][nutrient] == pytest.approx(value, rel=0.01), nutrient


def test_nutrition_per_serving_is_the_total_divided_by_the_serving_count():
    one = compute({**TOFU_SCRAMBLE, "servings": 1})["per_serving"]
    eight = compute({**TOFU_SCRAMBLE, "servings": 8})["per_serving"]

    for nutrient, total in one.items():
        assert eight[nutrient] == pytest.approx(total / 8, rel=1e-3)


def test_nutrition_names_the_datasets_the_figures_came_from():
    assert compute(TOFU_SCRAMBLE)["sources"] == ["USDA FoodData Central, SR Legacy 2018-04"]
    assert compute(CHEESE_SAUCE)["sources"] == [
        "FoodData Central Branded record 2486564, published 2023-02-16",
        "FoodData Central Branded record 2779028, published 2026-10-22",
        "USDA FoodData Central, SR Legacy 2018-04",
    ]


# ── Fail closed: the charter's three fixtures ────────────────────────────────


def codes(data):
    result = compute(data)
    assert result["status"] == "skipped"
    assert "per_serving" not in result
    return [reason["code"] for reason in result["reasons"]]


def test_nutrition_unknown_ingredient_emits_nothing():
    data = recipe(4, dry=[ing("All-purpose flour", 1, "cup"), ing("Moon dust", 1, "tsp")])

    assert codes(data) == ["ingredient_unmatched"]
    assert compute(data)["reasons"][0]["ingredient"] == "Moon dust"


def test_nutrition_vague_amount_emits_nothing():
    # "Toppings, to taste" is the catalogue's real case: still skipped after the allowance.
    toppings = ing("Toppings (lettuce, tomato, avocado, vegan mayo)", 1, "to taste")
    assert codes(recipe(4, dry=[ing("All-purpose flour", 1, "cup"), toppings])) == [
        "ingredient_unmatched"
    ]
    # A known food with a vague amount no rule covers.
    assert codes(recipe(4, wet=[ing("Maple syrup", 1, "to taste")])) == ["amount_vague"]
    assert codes(recipe(4, wet=[ing("Olive oil", 1, "pinch")])) == ["amount_vague"]
    assert codes(recipe(4, dry=[ing("All-purpose flour", 1, "spray")])) == ["amount_vague"]


@pytest.mark.parametrize("servings", [None, 0, -2, 2.5, "four", "", True, [4], float("nan")])
def test_nutrition_missing_or_invalid_yield_emits_nothing(servings):
    assert codes(recipe(servings, dry=[ing("All-purpose flour", 1, "cup")])) == ["yield_missing"]


def test_nutrition_no_yield_key_emits_nothing():
    assert codes({"ingredients": {"dry": [ing("All-purpose flour", 1, "cup")]}}) == [
        "yield_missing"
    ]


# ── Fail closed: everything else that does not resolve ───────────────────────


@pytest.mark.parametrize("amount", [None, "2", [1, 2], 0, -1, True, float("inf")])
def test_nutrition_amount_that_is_not_one_positive_number_emits_nothing(amount):
    assert codes(recipe(4, dry=[ing("All-purpose flour", amount, "cup")])) == ["amount_unparseable"]


def test_nutrition_unknown_unit_emits_nothing():
    assert codes(recipe(4, dry=[ing("All-purpose flour", 1, "handful")])) == ["unit_unknown"]
    assert codes(recipe(4, dry=[{"name": "All-purpose flour", "amount": 1, "units": 3}])) == [
        "unit_unknown"
    ]


def test_nutrition_count_or_volume_with_no_declared_weight_emits_nothing():
    # No weight is declared for "one flour" or for a cup of tempeh slices by the leaf.
    assert codes(recipe(4, dry=[ing("All-purpose flour", 2, "qty")])) == ["unit_not_convertible"]
    assert codes(recipe(4, dry=[ing("Garlic", 1, "leaves")])) == ["unit_not_convertible"]
    assert codes(recipe(4, dry=[ing("Vital wheat gluten", 1, "cloves")])) == [
        "unit_not_convertible"
    ]


def test_nutrition_counts_only_ten_percent_of_a_frying_bath():
    for oil, fried in [
        ("Vegetable oil", ing("Vegetable oil", 4, "cup", "For deep frying")),
        ("Neutral frying oil", ing("Neutral frying oil", 4, "cup")),
    ]:
        result = compute(recipe(1, wet=[fried]))
        full = counted(ing("Vegetable oil", 4, "cup"))
        line = result["lines"][0]
        assert line["name"] == oil
        assert line["grams"] == pytest.approx(full["grams"] / 10)
        assert result["per_serving"]["kcal"] == pytest.approx(full["grams"] / 10 * 8.84)
        assert line["note"] == "assumed 10% of the listed frying oil was absorbed"

    assert counted(ing("Olive oil", 2, "Tbsp", "for pan-frying")) == counted(
        ing("Olive oil", 2, "Tbsp")
    )
    assert "note" not in counted(ing("Vegetable oil", 1, "cup", "for the batter"))


def test_nutrition_counts_none_of_the_boiling_or_simmering_liquid():
    gluten = ing("Vital wheat gluten", 2, "cup")
    base = compute(recipe(4, a=[gluten]))
    for line in [
        ing("Vegetable broth", 4, "cups", "For simmering"),
        ing("Low-sodium vegetable broth", 1, "cup", "for simmering"),
        ing("Salt", 1, "Tbsp", "for boiling water"),
        ing("Salt", 1, "to taste", "for boiling water"),
        ing("Salt", 0.5, "tsp", "for parboiling tofu"),
        ing("Water", 2.25, "cup", "for boiling the rice"),
    ]:
        result = compute(recipe(4, a=[gluten, line]))
        assert result["per_serving"] == base["per_serving"]
        portion = result["lines"][1]
        assert portion.get("grams", portion.get("ml")) == 0
        assert result["lines"][1]["note"] == (
            "assumed none of the boiling or simmering liquid was consumed"
        )
    for line in [
        ing("Salt", 1, "tsp", "plus extra for boiling pasta"),
        ing("Vegetable broth", 1, "cup", "simmered until reduced"),
    ]:
        assert counted(line)["grams"] > 0
    assert codes(recipe(4, a=[gluten, ing("Salt", 1, "tsp", "for brining")])) == ["cooking_liquid"]
    assert codes(recipe(4, a=[gluten, ing("Salt", 1, "to taste", "for brining")])) == [
        "cooking_liquid"
    ]
    assert counted(ing("Salt", 1, "to taste"))["grams"] > 0
    assert codes(recipe(4, a=[gluten, ing("Salt", "unknown", "tsp", "for boiling water")])) == [
        "amount_unparseable"
    ]


@pytest.mark.parametrize(
    "name,notes",
    [
        ("Canned black beans", "no salt added, drained and rinsed"),
        ("Canned black beans (low sodium)", "drained and rinsed"),
    ],
)
def test_drained_beans_never_drop_the_sodium_qualifier(name, notes):
    assert codes(recipe(4, a=[ing(name, 1, "cup", notes)])) == ["sodium_variant"]


@pytest.mark.parametrize(
    "name, amount, unit, notes",
    [
        ("Potatoes", 2, "qty", "for boiling"),
        ("White rice", 1, "cup", "for boiling"),
        ("Elbow macaroni", 8, "oz", "for boiling"),
        ("Carrots", 1, "cup", "for simmering"),
    ],
)
def test_nutrition_counts_food_that_is_itself_boiled_or_simmered(name, amount, unit, notes):
    original = compute(recipe(2, a=[ing(name, amount, unit)]))
    result = compute(recipe(2, a=[ing(name, amount, unit, notes)]))
    assert result == original
    assert result["per_serving"]["kcal"] > 0
    assert result["lines"][0]["grams"] > 0


def counted(line, servings=1):
    result = compute(recipe(servings, a=[line]))
    assert result["status"] == "ok", result
    return result["lines"][0]


@pytest.mark.parametrize(
    "line, food",
    [
        (ing("Peanut butter", 1, "Tbsp", "creamy, unsalted"), "peanut_butter_unsalted"),
        (ing("Soy sauce", 1, "Tbsp", "reduced-sodium"), "soy_sauce_low_sodium"),
        (ing("Diced green chilies (canned)", 4, "oz"), "green_chiles_canned"),
        (ing("Brown lentils", 1.5, "cup", "Cooked and well-drained"), "lentils_cooked"),
        (ing("White rice", 2, "cup", "cooked"), "rice_white_cooked"),
        (ing("Brown lentils", 1, "cup", "rinsed"), "lentils_dry"),
        (ing("Raw cashews", 1, "cup", "soaked for 30 minutes, then drained"), "cashews"),
    ],
)
def test_nutrition_notes_can_name_a_more_specific_food(line, food):
    assert counted(line)["food"] == food


def test_nutrition_low_sodium_or_unsalted_line_never_counts_the_salted_food():
    flour = ing("All-purpose flour", 1, "cup")

    for line in [
        ing("Vegan butter", 4, "Tbsp", "unsalted"),
        ing("Vegetable broth (no salt added)", 1, "cup"),
    ]:
        assert codes(recipe(4, dry=[flour], wet=[line])) == ["sodium_variant"], line
    assert counted(ing("Vegetable broth", 1, "cup"))["food"] == "vegetable_broth"


@pytest.mark.parametrize(
    "line",
    [
        ing("Low-sodium vegetable broth", 1, "cup"),
        ing("Vegetable broth", 240, "ml", "low-sodium"),
        ing("Vegetable broth", 1, "cup", "unsalted or low-sodium"),
    ],
)
def test_nutrition_pacific_broth_uses_the_label_volume(line):
    result = compute(recipe(1, a=[line]))
    portion = result["lines"][0]
    assert portion["fdc_id"] == "2271033"
    assert portion["ml"] == 240 and "grams" not in portion
    assert result["per_serving"]["sodium_mg"] == 120
    assert result["per_serving"]["kcal"] == pytest.approx(14.4)
    assert codes(recipe(1, a=[ing("Low-sodium vegetable broth", 240, "g")])) == [
        "unit_not_convertible"
    ]


def test_nutrition_aquafaba_uses_the_selected_calorieking_cup():
    result = compute(recipe(2, a=[ing("Aquafaba (liquid from canned chickpeas)", 1, "cup")]))
    assert result["per_serving"] == {
        "kcal": 21.5,
        "protein_g": 1.2,
        "fat_g": 0.25,
        "saturated_fat_g": 0,
        "carbohydrate_g": 3.5,
        "fiber_g": 0,
        "sugars_g": 1.55,
        "sodium_mg": 3.5,
    }
    assert result["lines"][0]["source_id"] == "calorieking-aquafaba"
    assert result["sources"][0].startswith("CalorieKing")


@pytest.mark.parametrize(
    "line, fdc_id, grams, kcal",
    [
        (ing("Vegan mozzarella shreds", 0.25, "cup"), "2391027", 30, 99.9),
        (ing("Vegan mozzarella or provolone slices", 1, "slice"), "2391027", 22, 73.26),
        (ing("Plant-based ground meat alternative", 113, "g"), "2663629", 113, 230.52),
        (ing("Vegan mock chicken or seitan chunks", 57, "g"), "2665693", 57, 90.06),
        (ing("Shelf-stable vegan gnocchi", 1, "cup"), "2632546", 125, 197.5),
        (ing("Prepared polenta roll", 2, "slices"), "2665613", 100, 70),
        (ing("Vegan ricotta cheese", 0.25, "cup"), "2561120", 62, 99.82),
    ],
)
def test_nutrition_approved_product_portions(line, fdc_id, grams, kcal):
    result = compute(recipe(1, a=[line]))
    portion = result["lines"][0]
    assert (portion["fdc_id"], portion["grams"]) == (fdc_id, grams)
    assert result["per_serving"]["kcal"] == pytest.approx(kcal)


def test_nutrition_cooked_measure_of_a_food_mapped_only_dry_emits_nothing():
    for line in [
        ing("Elbow macaroni", 2, "cup", "cooked"),
        ing("Penne pasta", 8, "oz", "cooked according to package directions"),
        ing("Israeli couscous", 1, "cup", "pre-cooked"),
        ing("Lasagna noodles", 100, "g", "cooked"),
        ing("Penne pasta", 100, "g", "parboiled, not cooked through"),
    ]:
        assert codes(recipe(4, a=[line])) == ["cooked_or_dry"], line
    assert counted(ing("Spaghetti", 8, "oz", "uncooked"))["food"] == "pasta_dry"
    assert counted(ing("Cooked spaghetti or linguine", 4, "cup"))["food"] == "pasta_cooked"


def test_nutrition_drained_can_counts_the_drained_food_and_only_the_part_eaten():
    """SR Legacy: a can of chickpeas is 448 g in all, 254 g once drained and rinsed."""
    by_weight = counted(ing("Chickpeas", 15, "oz", "1 can, drained and rinsed"))
    assert by_weight["food"] == "chickpeas_drained"
    assert by_weight["grams"] == pytest.approx(15 * 28.349523125 * 254 / 448, rel=0.001)
    assert by_weight["note"] == "counted as 241 g drained for the nutrition figures"

    by_cup = counted(ing("Chickpeas", 1, "cup", "drained"))
    assert (by_cup["food"], by_cup["grams"], "note" in by_cup) == ("chickpeas_drained", 152, False)
    by_can = counted(ing("Chickpeas", 1, "can", "rinsed"))
    assert (by_can["food"], by_can["grams"]) == ("chickpeas_drained", 254)

    for notes in [None, "do not drain", "undrained, with their liquid"]:
        whole = counted(ing("Chickpeas", 15, "oz", notes))
        assert (whole["food"], "note" in whole) == ("chickpeas_canned", False)
        assert whole["grams"] == pytest.approx(425.24, abs=0.01)
    for notes in ["do not rinse or drain", "do not drain or rinse"]:
        whole = counted(ing("Chickpeas", 1, "can", notes))
        assert (whole["food"], whole["grams"]) == ("chickpeas_canned", 448)


def test_nutrition_negated_drained_rinsed_or_cooked_emits_nothing_where_it_matters():
    for line in [
        # A can: with its liquid or without decides the food and the weight.
        ing("Chickpeas", 1, "can", "not drained"),
        ing("Chickpeas", 15, "oz", "not drained, with the liquid"),
        ing("Chickpeas", 15, "oz", "drained but not rinsed"),
        ing("Chickpeas", 1, "cup", "rinsed, not drained"),
        ing("Pineapple chunks", 1, "cup", "canned, not drained"),
        ing("Canned pineapple chunks", 1, "cup", "not drained"),
        # The word would otherwise pick the drained or the cooked entry.
        ing("Pineapple chunks", 1, "cup", "not drained"),
        ing("Black beans", 1.5, "cup", "not rinsed or drained"),
        ing("White rice", 100, "g", "not cooked"),
        ing("White rice", 100, "g", "not fully cooked"),
        ing("White rice", 100, "g", "isn’t cooked yet"),
    ]:
        assert codes(recipe(4, a=[line])) == ["state_negated"], line

    # Where the state names no other entry and no can, the food stands as listed.
    assert counted(ing("White rice", 100, "g", "not rinsed"))["food"] == "rice_white_dry"
    assert counted(ing("White rice", 100, "g", "uncooked"))["food"] == "rice_white_dry"
    assert counted(ing("White rice", 100, "g", "cooked"))["food"] == "rice_white_cooked"
    assert counted(ing("Pineapple chunks", 1, "cup", "drained"))["food"] == "pineapple_canned"


# KAN-424, the wider reading of a ruled-out state. Each line below, with what
# Backend dev 7b789d46 counted for it (food, grams; None where it counted
# nothing) and whether the line is now withheld. The dev column was taken by
# running that commit over these same lines.
DEV_7B789D4 = [
    (("White rice", 100, "g", "dry, not rinsed or cooked"), ("rice_white_cooked", 100.0), True),
    (
        ("Chickpeas", 1, "can", "not cooked or drained, include all the liquid"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (("Capers", 2, "tbsp", "not drained, include brine"), ("capers", 17.2), True),
    (("Drained chickpeas", 1, "cup", "not rinsed"), ("chickpeas_drained", 152.0), True),
    (("Chickpeas", 1, "can", "don\u2019t drain"), ("chickpeas_drained", 254.0), True),
    (("Canned pineapple chunks", 1, "cup", "do not drain"), ("pineapple_canned", 181.0), True),
    (("Black beans", 1, "cup", "cooked, not drained, include all the liquid"), None, False),
    (("Chickpeas", 1, "can", "neither drained nor rinsed"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "not rinsed or drained"), None, False),
    (("Chickpeas", 1, "can", "not drained/rinsed"), None, False),
    (("Chickpeas", 1, "can", "not drained and not rinsed"), None, False),
    (("Chickpeas", 1, "can", "don't forget to drain"), ("chickpeas_drained", 254.0), False),
    (("Chickpeas", 1, "can", "not fully drained"), None, False),
    (("Black beans", 1, "can", "no salt added, drained and rinsed"), None, False),
    (("Canned black beans", 1, "cup", "no salt added, drained and rinsed"), None, False),
    (("WH\u0130TE R\u0130CE (not cooked)", 100, "g", None), None, False),
    (("White rice", 100, "g", "skip pre-cooking"), ("rice_white_dry", 100.0), False),
    (("Garlic", 2, "cloves", "avoid burning"), ("garlic", 6.0), False),
    (("White rice", 100, "g", "hasn\u2019t been cooked"), None, False),
    (("Chickpeas", 1, "can", "haven\u2019t been drained"), None, False),
    (("Chickpeas (solids only)", 1, "can", "not rinsed"), None, False),
    (("Chickpeas (liquid discarded)", 1, "can", "not rinsed"), None, False),
    (("Chickpeas (predrained)", 1, "can", "not rinsed"), None, False),
    (("Chickpeas (not prerinsed)", 1, "can", "do not drain"), None, False),
    (
        ("Chickpeas", 1, "can", "un\u2011drained, keep the liquid"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (("Chickpeas", 1, "can", "don\uff07t drain"), ("chickpeas_drained", 254.0), True),
    (
        ("Chickpeas", 1, "can", "avoid the temptation to drain; keep all the liquid"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (
        ("Garlic", 2, "cloves", "add to a non-stick pan and cook until fragrant"),
        ("garlic", 6.0),
        False,
    ),
    (("Black beans", 1.5, "cup", "not rinsed or drained"), None, False),
    (("Chickpeas", 1, "can", "don\u2018t drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "don\u00b4t drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "dont drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "do not\u00a0drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "do\u00a0not drain"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "un-drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "un\u2010drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "un\u2013drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "non-drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "NOT DRA\u0130NED"), ("chickpeas_canned", 448.0), False),
    (("White rice", 100, "g", "un-cooked"), ("rice_white_cooked", 100.0), True),
    (("White rice", 100, "g", "un\u2011cooked"), ("rice_white_cooked", 100.0), True),
    (("White rice", 100, "g", "non-cooked"), ("rice_white_cooked", 100.0), True),
    (("Chickpeas", 1, "can", "without draining"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "no need to drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "never drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "skip the rinse"), ("chickpeas_drained", 254.0), True),
    (
        ("Chickpeas", 1, "can", "do not bother to drain or rinse"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (("Chickpeas", 1, "can", "does not need to be drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "shouldn't be drained"), None, False),
    (("Chickpeas", 1, "can", "cannot be drained"), ("chickpeas_drained", 254.0), True),
    (
        ("Chickpeas", 1, "can", "instead of drained, use the whole can"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (("Chickpeas", 1, "can", "rather than drained"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "drained; no need to rinse"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "drained, do not rinse"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 15, "oz", "don\u2019t drain"), ("chickpeas_drained", 241.113), True),
    (("Chickpeas", 1, "cup", "don\u2019t drain"), ("chickpeas_drained", 152.0), True),
    (("Garbanzo beans", 1, "can", "don\u2019t rinse"), ("chickpeas_drained", 254.0), True),
    (("Canned black beans", 1, "cup", "don\u2019t drain"), ("black_beans_drained", 172.0), True),
    (
        ("Canned black beans", 1, "cup", "not cooked or drained"),
        ("black_beans_drained", 172.0),
        True,
    ),
    (("Cannellini beans", 1, "cup", "don\u2019t drain"), None, False),
    (("Hearts of palm", 1, "cup", "don\u2019t drain"), None, False),
    (("White rice", 1, "cup", "neither rinsed nor cooked"), ("rice_white_cooked", 158.0), True),
    (("White rice", 1, "cup", "cooked rather than dry"), ("rice_white_cooked", 158.0), False),
    (("White rice", 1, "cup", "dry rather than cooked"), ("rice_white_cooked", 158.0), True),
    (("White rice", 1, "cup", "dry instead of cooked"), ("rice_white_cooked", 158.0), True),
    (("Jasmine rice", 1, "cup", "not rinsed/cooked"), ("rice_white_cooked", 158.0), True),
    (("Lentils", 1, "cup", "not rinsed or cooked"), None, False),
    (("Brown lentils", 1, "cup", "not rinsed or cooked"), ("lentils_cooked", 198.0), True),
    (("Spaghetti", 8, "oz", "not rinsed or cooked"), ("pasta_cooked", 226.796), True),
    (("Capers", 2, "tbsp", "undrained"), ("capers", 17.2), True),
    (("Capers", 2, "tbsp", "do not drain"), ("capers", 17.2), True),
    (("Capers", 2, "tbsp", "without draining"), ("capers", 17.2), True),
    (("Rinsed chickpeas", 1, "cup", "do not drain"), ("chickpeas_drained", 152.0), True),
    (("Drained chickpeas", 1, "cup", "don\u2019t rinse"), ("chickpeas_drained", 152.0), True),
    (("Drained black beans", 1, "cup", "unrinsed"), ("black_beans_drained", 172.0), True),
    (("Canned pineapple chunks", 1, "cup", "undrained"), ("pineapple_canned", 181.0), True),
    (("Canned pineapple chunks", 1, "cup", "don\u2019t drain"), ("pineapple_canned", 181.0), True),
    (("Pineapple chunks", 1, "cup", "canned, do not drain"), ("pineapple_canned", 181.0), True),
    (("Drained pineapple", 1, "cup", "not drained"), ("pineapple_canned", 181.0), True),
    (
        ("Sun dried tomatoes packed in oil", 0.5, "cup", "not drained"),
        ("sun_dried_tomatoes_oil", 55.0),
        True,
    ),
    (
        ("White rice", 100, "g", "dry, not rinsed, drained or cooked"),
        ("rice_white_cooked", 100.0),
        True,
    ),
    (("White rice", 100, "g", "not rinsed, cooked"), ("rice_white_cooked", 100.0), True),
    (
        ("White rice", 100, "g", "not rinsed, cooked until tender"),
        ("rice_white_cooked", 100.0),
        False,
    ),
    (("Chickpeas", 1, "can", "do *not* drain"), ("chickpeas_drained", 254.0), True),
    (("Chickpeas", 1, "can", "don t drain"), ("chickpeas_drained", 254.0), True),
    (
        ("Chickpeas", 1, "can", "do not, under any circumstances, drain"),
        ("chickpeas_drained", 254.0),
        True,
    ),
    (("Chickpeas", 1, "can", "do not rinse"), ("chickpeas_canned", 448.0), True),
    (("Chickpeas", 1, "can", "don't rinse"), ("chickpeas_canned", 448.0), True),
    (("Chickpeas", 1, "can", "unrinsed"), ("chickpeas_canned", 448.0), True),
    (("Chickpeas", 1, "can", "without rinsing"), ("chickpeas_canned", 448.0), True),
    (("Chickpeas (solids only)", 1, "can", "do not rinse"), ("chickpeas_canned", 448.0), True),
    (("Cannellini beans", 1, "cup", "do not rinse"), ("white_beans_canned", 262.0), True),
    (("Hearts of palm", 1, "cup", "unrinsed"), ("hearts_of_palm", 146.0), True),
    (("Canned black beans", 1, "cup", "no need to rinse"), ("black_beans_drained", 172.0), True),
    (("Garlic", 2, "cloves", "do not rinse"), ("garlic", 6.0), False),
    (("Garlic", 2, "cloves", "not cooked"), ("garlic", 6.0), False),
    (("Chickpeas", 1, "can", None), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "do not drain"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "don't drain"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "do not rinse or drain"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "do not drain or rinse"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 1, "can", "undrained"), ("chickpeas_canned", 448.0), False),
    (("Chickpeas", 15, "oz", "undrained, with their liquid"), ("chickpeas_canned", 425.243), False),
    (("Chickpeas", 1, "can", "drained"), ("chickpeas_drained", 254.0), False),
    (("Chickpeas", 1, "can", "drained and rinsed"), ("chickpeas_drained", 254.0), False),
    (("Chickpeas", 1, "can", "rinsed and drained well"), ("chickpeas_drained", 254.0), False),
    (
        ("Chickpeas", 1, "can", "don't forget to drain and rinse"),
        ("chickpeas_drained", 254.0),
        False,
    ),
    (("Chickpeas", 1, "can", "do not skip rinsing; drained"), ("chickpeas_drained", 254.0), False),
    (("Chickpeas", 1, "can", "not only drained but rinsed"), None, False),
    (("Chickpeas", 1, "can", "drained and rinsed, not dried"), ("chickpeas_drained", 254.0), False),
    (
        ("Chickpeas", 1, "can", "drained, not the low-salt kind"),
        ("chickpeas_drained", 254.0),
        False,
    ),
    (
        ("Chickpeas", 1, "can", "drained and rinsed, not cooked further"),
        ("chickpeas_drained", 254.0),
        False,
    ),
    (
        ("Chickpeas", 1, "can", "add to a non-stick pan, drained"),
        ("chickpeas_drained", 254.0),
        False,
    ),
    (("Capers", 2, "tbsp", None), ("capers", 17.2), False),
    (("Capers", 2, "tbsp", "drained"), ("capers", 17.2), False),
    (("Capers", 2, "tbsp", "drained but not rinsed"), ("capers", 17.2), False),
    (("Capers", 2, "tbsp", "not chopped"), ("capers", 17.2), False),
    (("Drained chickpeas", 1, "cup", None), ("chickpeas_drained", 152.0), False),
    (("Drained chickpeas", 1, "cup", "not dried"), ("chickpeas_drained", 152.0), False),
    (("Canned pineapple chunks", 1, "cup", "drained"), ("pineapple_canned", 181.0), False),
    (("Crushed tomatoes", 1, "cup", "undrained"), ("crushed_tomatoes", 242.0), False),
    (("Crushed tomatoes", 1, "cup", "do not drain"), ("crushed_tomatoes", 242.0), False),
    (("Canned crushed tomatoes", 1, "cup", "undrained"), ("crushed_tomatoes", 242.0), False),
    (("Canned green chiles", 0.5, "cup", "undrained"), ("green_chiles_canned", 69.5), False),
    (("Coconut milk", 1, "cup", "do not drain"), ("coconut_milk", 226.0), False),
    (("Black olives", 2, "tbsp", "not rinsed"), ("olives_black", 16.8), False),
    (("White rice", 100, "g", "uncooked"), ("rice_white_dry", 100.0), False),
    (("White rice", 100, "g", "not rinsed"), ("rice_white_dry", 100.0), False),
    (("White rice", 100, "g", "do not rinse"), ("rice_white_dry", 100.0), False),
    (("White rice", 100, "g", "cooked"), ("rice_white_cooked", 100.0), False),
    (("White rice", 100, "g", "cooked, not rinsed"), ("rice_white_cooked", 100.0), False),
    (("White rice", 100, "g", "pre-cooked"), ("rice_white_cooked", 100.0), False),
    (("Cooked rice", 2, "cup", "day-old, not freshly cooked"), ("rice_white_cooked", 316.0), False),
    (("Cooked rice", 2, "cup", "not rinsed"), ("rice_white_cooked", 316.0), False),
    (("Cooked lentils", 1, "cup", "not drained"), ("lentils_cooked", 198.0), False),
    (("Spaghetti", 8, "oz", "uncooked"), ("pasta_dry", 226.796), False),
    (("Firm tofu", 200, "g", "not drained"), ("tofu_firm", 200.0), False),
    (("Firm tofu", 200, "g", "drained but not pressed"), ("tofu_firm", 200.0), False),
    (
        ("Olive oil", 1, "tbsp", "for the non-stick pan; do not let the cooked garlic burn"),
        ("olive_oil", 13.5),
        False,
    ),
    (("Yellow onion", 1, "each", "not cooked"), ("onion", 110.0), False),
]


def printed(line):
    result = compute(recipe(1, a=[line]))
    if result["status"] != "ok":
        return None
    got = result["lines"][0]
    return got["food"], round(got["grams"], 3)


@pytest.mark.parametrize("line, dev, withheld", DEV_7B789D4)
def test_nutrition_wider_negation_prints_what_dev_printed_or_nothing(line, dev, withheld):
    now = printed(ing(*line))
    assert now in (dev, None), "a figure dev 7b789d46 did not print"
    assert (now is None) == (withheld or dev is None)


def test_nutrition_wider_negation_is_one_check_after_the_reading_dev_had(monkeypatch):
    """With the added check off, every line is counted exactly as dev 7b789d46 counted it."""
    monkeypatch.setattr(calculator, "_counted_state_ruled_out", lambda *_: False)
    for line, dev, _ in DEV_7B789D4:
        assert printed(ing(*line)) == dev, line


def test_nutrition_wider_negation_never_prints_a_figure_the_older_reading_did_not(monkeypatch):
    """Every pairing of a negation, a state and a food: the same figure, or none."""
    foods = [
        ("Chickpeas", "can"),
        ("Chickpeas", "cup"),
        ("Chickpeas (solids only)", "can"),
        ("Canned black beans", "cup"),
        ("Cannellini beans", "cup"),
        ("Drained chickpeas", "cup"),
        ("Capers", "tbsp"),
        ("Canned pineapple chunks", "cup"),
        ("Pineapple chunks", "cup"),
        ("White rice", "cup"),
        ("Cooked rice", "cup"),
        ("Brown lentils", "cup"),
        ("Spaghetti", "oz"),
        ("Crushed tomatoes", "cup"),
        ("Garlic", "cloves"),
    ]
    negations = ["", "not ", "do not ", "don't ", "don\u2019t ", "dont ", "never ", "no need to "]
    negations += [
        "without ",
        "avoid ",
        "skip ",
        "un-",
        "un\u2011",
        "un",
        "non-",
        "hasn\u2019t been ",
    ]
    negations += ["instead of ", "rather than ", "neither ", "don't forget to ", "not only "]
    states = ["drain", "drained", "draining", "rinse", "rinsed", "rinsing", "cooked", "pre-cooked"]
    states += ["drained or rinsed", "rinsed or cooked", "cooked or drained", "drained nor rinsed"]
    tails = ["", ", keep the liquid", ", drained", "; cooked"]
    lines = [
        ing(name, 1, unit, f"{negation}{state}{tail}")
        for name, unit in foods
        for negation in negations
        for state in states
        for tail in tails
    ]
    now = [printed(line) for line in lines]
    monkeypatch.setattr(calculator, "_counted_state_ruled_out", lambda *_: False)
    before = [printed(line) for line in lines]
    for line, was, is_now in zip(lines, before, now):
        assert is_now in (was, None), line
    assert sum(was is not None and is_now is None for was, is_now in zip(before, now)) > 500
    assert sum(is_now is not None for is_now in now) > 500


@pytest.mark.parametrize(
    "text, ruled_out",
    [
        ("dry, not rinsed or cooked", {"rinsed", "cooked"}),
        ("not cooked or drained, include all the liquid", {"cooked", "drained"}),
        ("neither drained nor rinsed", {"drained", "rinsed"}),
        ("not drained/rinsed", {"drained", "rinsed"}),
        ("not drained, rinsed", {"drained", "rinsed"}),
        ("not rinsed, drained or cooked", {"rinsed", "drained", "cooked"}),
        ("not rinsed, cooked until tender", {"rinsed"}),
        ("not rinsed; cooked", {"rinsed"}),
        ("do *not* drain", {"drained"}),
        ("don t drain", {"drained"}),
        ("do not, under any circumstances, drain", {"drained"}),
        ("do not (ever) drain", {"drained"}),
        ("not too salty, drained", set()),
        ("drained or not, cooked through", set()),
        ("drained but not rinsed", {"rinsed"}),
        ("not rinsed but drained", {"rinsed"}),
        ("don\u2019t drain", {"drained"}),
        ("don\uff07t drain", {"drained"}),
        ("dont drain", {"drained"}),
        ("do not\u00a0drain", {"drained"}),
        ("hasn\u2019t been cooked", {"cooked"}),
        ("haven\u2019t been drained", {"drained"}),
        ("un\u2011drained, keep the liquid", {"drained"}),
        ("un-cooked", {"cooked"}),
        ("uncooked", {"cooked"}),
        ("undrained and unrinsed", {"drained", "rinsed"}),
        ("NOT DRA\u0130NED", {"drained"}),
        ("avoid the temptation to drain; keep all the liquid", {"drained"}),
        ("no need to rinse", {"rinsed"}),
        ("without draining", {"drained"}),
        ("dry instead of cooked", {"cooked"}),
        ("does not need to be drained", {"drained"}),
        ("not one two three four drained", {"drained"}),
        # Nothing ruled out.
        ("drained and rinsed", set()),
        ("don't forget to drain", set()),
        ("do not skip rinsing", set()),
        ("not only drained but rinsed", set()),
        ("no salt added, drained and rinsed", set()),
        ("add to a non-stick pan and cook until fragrant", set()),
        ("not the low-salt kind, drained", set()),
        ("cooked until tender, do not overcook", set()),
        ("not one two three four five drained", set()),
    ],
)
def test_nutrition_wider_negation_reads_what_a_line_rules_out(text, ruled_out):
    assert calculator._ruled_out(text) == ruled_out


def test_nutrition_wording_that_rules_out_nothing_about_the_food_counted_still_counts():
    garlic = counted(ing("Garlic", 2, "cloves", "add to a non-stick pan and cook until fragrant"))
    assert (garlic["food"], garlic["grams"]) == ("garlic", 6)
    for line, food in [
        (ing("Chickpeas", 1, "can", "do not drain"), "chickpeas_canned"),
        (ing("Chickpeas", 1, "can", "undrained"), "chickpeas_canned"),
        (ing("Chickpeas", 1, "can", "don't forget to drain and rinse"), "chickpeas_drained"),
        (ing("Chickpeas", 1, "can", "drained and rinsed, not cooked further"), "chickpeas_drained"),
        (ing("Crushed tomatoes", 1, "cup", "undrained"), "crushed_tomatoes"),
        (ing("Capers", 2, "tbsp", "drained but not rinsed"), "capers"),
        (ing("White rice", 100, "g", "uncooked"), "rice_white_dry"),
        (ing("White rice", 100, "g", "cooked, not rinsed"), "rice_white_cooked"),
        (ing("Cooked rice", 2, "cup", "day-old, not freshly cooked"), "rice_white_cooked"),
        (ing("Firm tofu", 200, "g", "not drained"), "tofu_firm"),
    ]:
        assert counted(line)["food"] == food, line


def test_nutrition_drained_can_with_no_declared_drained_weight_emits_nothing():
    for line in [
        ing("Hearts of palm", 28, "oz", "drained, rinsed, and chopped"),
        ing("Cannellini beans", 15, "oz", "canned, rinsed and drained"),
        ing("Canned black beans", 15, "oz", "rinsed, drained, and patted very dry"),
    ]:
        assert codes(recipe(4, a=[line])) == ["drained_weight"], line
    # A cup of drained black beans is a measure of the drained food itself.
    by_cup = counted(ing("Black beans", 1.5, "cup", "rinsed and drained"))
    assert (by_cup["food"], by_cup["fdc_id"], by_cup["grams"]) == (
        "black_beans_drained",
        "2644285",
        258,
    )


def test_nutrition_line_that_uses_only_part_of_what_is_listed_emits_nothing():
    flour = ing("All-purpose flour", 1, "cup")
    cream = ing("Full-fat coconut milk", 14, "oz", "Chilled overnight, scoop out the solid cream")
    brine = ing("Canned coconut milk", 1, "cup", "liquid discarded")

    assert codes(recipe(4, dry=[flour], other=[cream])) == ["part_used"]
    assert codes(recipe(4, dry=[flour], other=[brine])) == ["part_used"]
    assert compute(recipe(4, dry=[flour], other=[ing("Coconut milk", 1, "cup", "well-shaken")]))[
        "status"
    ] == ("ok")


def test_nutrition_reports_every_reason_not_only_the_first():
    data = recipe(
        None,
        dry=[ing("Moon dust", 1, "tsp"), ing("All-purpose flour", [1, 2], "cup")],
        wet=[ing("Olive oil", 1, "glug"), "olive oil"],
    )

    assert sorted(codes(data)) == [
        "amount_unparseable",
        "ingredient_unmatched",
        "ingredient_unmatched",
        "unit_unknown",
        "yield_missing",
    ]


@pytest.mark.parametrize(
    "data",
    [None, [], "recipe", {}, {"servings": 4}, {"servings": 4, "ingredients": []}]
    + [{"servings": 4, "ingredients": {"dry": []}}],
)
def test_nutrition_malformed_recipe_is_a_reason_not_an_exception(data):
    assert "no_ingredients" in codes(data)


def test_nutrition_group_that_is_not_a_list_emits_nothing():
    """A group the page cannot list must not be dropped from the sum without a word."""
    flour = ing("All-purpose flour", 1, "cup")

    for wet in ["2 cups oil", {"name": "Olive oil", "amount": 1, "units": "cup"}, None, 3]:
        assert codes(recipe(4, dry=[flour], wet=wet)) == ["ingredient_unmatched"], wet


def test_nutrition_recipe_of_only_uncounted_lines_emits_nothing():
    assert codes(recipe(4, dry=[ing("Black pepper", 1, "pinch"), ing("Wooden skewers", 8, "qty")]))


# ── Vague amounts: the allowance, case by case ───────────────────────────────


def lines(data):
    return {line["name"]: line for line in compute(data)["lines"]}


def test_nutrition_pinch_or_dash_of_salt_counts_as_an_eighth_teaspoon_each():
    flour = ing("All-purpose flour", 1, "cup")
    counted = lines(recipe(4, dry=[flour, ing("Salt", 1, "pinch"), ing("Kosher salt", 2, "dash")]))

    assert counted["Salt"]["grams"] == pytest.approx(0.75)
    assert counted["Salt"]["note"] == "counted as 1/8 tsp for the nutrition figures"
    # Two dashes are two eighths; kosher salt is lighter by the spoon (1.2 g per 1/4 tsp).
    assert counted["Kosher salt"]["grams"] == pytest.approx(1.2)
    assert counted["Kosher salt"]["note"] == "counted as 1/4 tsp for the nutrition figures"


def test_nutrition_salt_to_taste_counts_as_an_eighth_teaspoon_per_serving():
    flour = ing("All-purpose flour", 1, "cup")
    for servings, grams, text in [(4, 3.0, "1/2 tsp"), (6, 4.5, "3/4 tsp"), (1, 0.75, "1/8 tsp")]:
        salt = lines(recipe(servings, dry=[flour, ing("Salt", 1, "to taste")]))["Salt"]
        assert salt["grams"] == pytest.approx(grams)
        assert salt["note"] == (
            f"counted as {text} (1/8 tsp per serving) for the nutrition figures"
        )


def test_nutrition_cooking_spray_counts_as_half_a_teaspoon_of_the_named_oil():
    flour = ing("All-purpose flour", 1, "cup")
    counted = lines(
        recipe(
            4, dry=[flour], wet=[ing("Olive oil spray", 3, "spray"), ing("Canola oil", 1, "spray")]
        )
    )

    # Half a teaspoon however many sprays: FoodData Central has 1 tsp of either oil at 4.5 g.
    assert counted["Olive oil spray"]["grams"] == pytest.approx(2.25)
    assert counted["Olive oil spray"]["food"] == "olive_oil"
    assert counted["Canola oil"]["food"] == "canola_oil"
    assert counted["Canola oil"]["note"] == "counted as 1/2 tsp for the nutrition figures"


def test_nutrition_a_can_of_cooking_spray_is_cooking_spray():
    flour = ing("All-purpose flour", 1, "cup")
    counted = lines(recipe(4, dry=[flour], wet=[ing("Olive oil spray", 1, "can", "For baking")]))

    assert counted["Olive oil spray"]["grams"] == pytest.approx(2.25)
    assert counted["Olive oil spray"]["note"] == "counted as 1/2 tsp for the nutrition figures"
    # A measured spoonful of it is still measured, and a can of anything else is a can.
    spoon = lines(recipe(4, dry=[flour], wet=[ing("Olive oil spray", 1, "Tbsp")]))
    assert spoon["Olive oil spray"]["grams"] == pytest.approx(13.5)
    assert "note" not in spoon["Olive oil spray"]
    assert codes(recipe(4, dry=[flour], wet=[ing("Olive oil", 1, "can")])) == [
        "unit_not_convertible"
    ]


def test_nutrition_unit_that_states_its_own_weight_is_that_weight():
    tofu = lines(recipe(4, dry=[ing("Extra firm tofu", 1, "block (14 oz)")]))["Extra firm tofu"]
    assert tofu["grams"] == pytest.approx(396.893, abs=0.01)
    two = lines(recipe(4, dry=[ing("Extra firm tofu", 2, "Block (400 g)")]))["Extra firm tofu"]
    assert two["grams"] == pytest.approx(800)
    # A bare block, or a bracket that is not a weight, states nothing.
    assert codes(recipe(4, dry=[ing("Extra firm tofu", 1, "block")])) == ["unit_not_convertible"]
    assert codes(recipe(4, dry=[ing("Extra firm tofu", 1, "block (large)")])) == ["unit_unknown"]
    assert codes(recipe(4, dry=[ing("Extra firm tofu", 1, "block (2 cups)")])) == ["unit_unknown"]


@pytest.mark.parametrize("unit", ["pinch", "dash", "to taste"])
@pytest.mark.parametrize("name", ["Black pepper", "Ground cumin", "Fresh parsley", "Dried oregano"])
def test_nutrition_vague_herb_or_spice_counts_as_nothing(name, unit):
    flour = ing("All-purpose flour", 1, "cup")
    with_spice = compute(recipe(4, dry=[flour, ing(name, 1, unit)]))
    without = compute(recipe(4, dry=[flour]))

    assert with_spice["per_serving"] == without["per_serving"]
    spice = next(line for line in with_spice["lines"] if line["name"] == name)
    assert spice["grams"] == 0
    assert spice["note"] == "not counted in the nutrition figures"


def test_nutrition_measured_spice_is_counted_like_any_ingredient():
    flour = ing("All-purpose flour", 1, "cup")
    with_spice = compute(recipe(1, dry=[flour, ing("Ground cumin", 1, "Tbsp")]))["per_serving"]
    without = compute(recipe(1, dry=[flour]))["per_serving"]

    # 1 tsp of cumin seed is 2.1 g, so a tablespoon is 6.3 g, at 375 kcal per 100 g.
    assert with_spice["kcal"] - without["kcal"] == pytest.approx(23.625, rel=0.01)


# ── Only fields whose inputs all resolved ────────────────────────────────────


def test_nutrition_field_is_left_out_when_one_food_has_no_value_for_it():
    with_sugars = compute(recipe(2, dry=[ing("All-purpose flour", 1, "cup")]))["per_serving"]
    # The Bragg record has no sugars value; tempeh has neither fiber nor sugars.
    no_sugars = compute(
        recipe(2, dry=[ing("All-purpose flour", 1, "cup"), ing("Nutritional yeast", 1, "Tbsp")])
    )["per_serving"]
    tempeh = compute(recipe(2, dry=[ing("Tempeh", 8, "oz")]))["per_serving"]

    assert "sugars_g" in with_sugars
    assert "sugars_g" not in no_sugars and "fiber_g" in no_sugars
    assert "sugars_g" not in tempeh and "fiber_g" not in tempeh
    assert {"kcal", "protein_g", "fat_g", "carbohydrate_g"} <= set(tempeh)


def test_nutrition_fat_free_food_with_no_saturated_fat_value_counts_as_zero():
    # Bragg lists 0 g fat and no saturated fat line: none at all, not unknown.
    result = compute(recipe(1, dry=[ing("Nutritional yeast", 2, "Tbsp")]))["per_serving"]

    assert result["fat_g"] == 0
    assert result["saturated_fat_g"] == 0


def test_nutrition_line_uncounted_as_zero_does_not_cost_a_field():
    # Dried rosemary has no sugars value, but a pinch of it counts as nothing.
    flour = ing("All-purpose flour", 1, "cup")
    result = compute(recipe(2, dry=[flour, ing("Dried rosemary", 1, "pinch")]))["per_serving"]

    assert "sugars_g" in result


# ── Names, units and stand-ins ───────────────────────────────────────────────


def test_nutrition_name_matching_ignores_case_brackets_accents_and_declared_words():
    names = [
        "  ALL-PURPOSE Flour (for breading) ",
        "Organic all purpose flour",
        "all‑purpose flour",
    ]
    grams = {
        lines(recipe(1, dry=[ing(name, 1, "cup")]))[name.strip()]["grams"] for name in names[:2]
    }

    assert grams == {125.0}
    assert compute(recipe(1, dry=[ing("Jalapeño", 1, "qty")]))["status"] == "ok"
    # Not the same food: nothing strips "vegan", "dried" or "cooked".
    assert codes(recipe(1, dry=[ing("Butter", 1, "Tbsp")])) == ["ingredient_unmatched"]
    assert lines(recipe(1, dry=[ing("Dried basil", 1, "tsp")]))["Dried basil"]["food"] == (
        "basil_dried"
    )


@pytest.mark.parametrize(
    "amount, unit, grams",
    [
        (1, "tsp", 4.2),
        (3, "teaspoons", 12.6),
        (1, "Tbsp", 12.5),
        (2, "tablespoons", 25.0),
        (0.5, "cups", 100.0),
        (8, "oz", 226.796),
        (1, "lb", 453.592),
        (250, "g", 250.0),
        (0.5, "kg", 500.0),
        (100, "ml", 84.535),
    ],
)
def test_nutrition_units_convert_to_grams_through_the_declared_table(amount, unit, grams):
    # Granulated sugar: FoodData Central has 1 tsp = 4.2 g and 1 cup = 200 g.
    sugar = lines(recipe(1, dry=[ing("Granulated sugar", amount, unit)]))["Granulated sugar"]

    assert sugar["grams"] == pytest.approx(grams, rel=1e-4)


@pytest.mark.parametrize(
    "name, amount, unit, grams",
    [
        # A plum tomato is 62 g and a medium round one 123 g, on the same FoodData Central food.
        ("Roma tomatoes", 4, "qty", 248.0),
        ("Roma tomatoes", 2, "medium", 124.0),
        ("Tomatoes", 4, "qty", 492.0),
        ("Tomatoes", 1, "large", 182.0),
        # A size in the name is the size counted: 150 g large, 110 g medium, 70 g small.
        ("Large yellow onion", 1, "qty", 150.0),
        ("Large yellow onions", 2, "", 300.0),
        ("Yellow onion", 1, "qty", 110.0),
        ("Small yellow onion", 2, "each", 140.0),
        ("Medium yellow onion", 1, "qty", 110.0),
        ("Yellow onion", 1, "large", 150.0),
        # By the cup the size does not matter.
        ("Large yellow onion", 1, "cup", 160.0),
        ("Roma tomatoes", 1, "cup", 180.0),
    ],
)
def test_nutrition_count_units_use_the_weight_of_the_item_named(name, amount, unit, grams):
    line = lines(recipe(1, dry=[ing(name, amount, unit)]))[name]

    assert line["grams"] == pytest.approx(grams)


@pytest.mark.parametrize(
    "name, amount, unit, notes, grams",
    [
        # Notes that open with the size say it of the item.
        ("Yellow onion", 1, "qty", "large, chopped", 150.0),
        ("Yellow onion", 2, "qty", "Small, finely chopped", 140.0),
        ("Yellow onion", 1, "qty", "medium size, diced", 110.0),
        ("Zucchini", 2, "qty", "large-sized; diced", 646.0),
        ("Yellow onion", 1, "each", "large", 150.0),
        # A size word anywhere else describes the cut, and the name's own size wins.
        ("Yellow onion", 1, "qty", "cut into large wedges", 110.0),
        ("Yellow onion", 1, "qty", "small dice", 110.0),
        ("Sourdough bread", 2, "slices", "medium-thick sliced", 98.0),
        ("Small yellow onion", 1, "qty", "large, rough pieces", 70.0),
        ("Yellow onion", 1, "cup", "large, chopped", 160.0),
    ],
)
def test_nutrition_count_units_read_a_size_the_notes_open_with(name, amount, unit, notes, grams):
    line = lines(recipe(1, dry=[ing(name, amount, unit, notes)]))[name]

    assert line["grams"] == pytest.approx(grams)


def test_nutrition_size_with_no_declared_weight_emits_nothing():
    # FoodData Central has no large plum tomato, and no size makes an unknown food known.
    assert codes(recipe(1, dry=[ing("Roma tomatoes", 2, "large")])) == ["unit_not_convertible"]
    assert codes(recipe(1, dry=[ing("Large roma tomatoes", 2, "qty")])) == ["unit_not_convertible"]
    assert codes(recipe(1, dry=[ing("Large moon rocks", 2, "qty")])) == ["ingredient_unmatched"]
    assert codes(recipe(1, dry=[ing("Roma tomatoes", 2, "qty", "large, halved")])) == [
        "unit_not_convertible"
    ]


def test_nutrition_stand_in_and_brand_are_recorded_on_the_line():
    counted = lines(
        recipe(
            2,
            wet=[ing("Unsweetened plant milk", 1, "cup"), ing("Soy milk", 1, "cup")],
            dry=[ing("Nutritional yeast", 1, "Tbsp"), ing("Vegan butter", 1, "Tbsp")],
        )
    )

    assert counted["Unsweetened plant milk"]["stand_in"] == "unsweetened soy milk"
    assert "stand_in" not in counted["Soy milk"]
    assert counted["Nutritional yeast"]["product"] == "Bragg Nutritional Yeast"
    assert counted["Vegan butter"]["product"] == "Earth Balance Original Buttery Spread"
    assert counted["Vegan butter"]["fdc_id"] == "2779028"


def test_nutrition_non_food_line_counts_as_nothing():
    flour = ing("All-purpose flour", 1, "cup")
    with_skewers = compute(recipe(2, dry=[flour, ing("Wooden skewers", 8, "qty")]))

    assert with_skewers["per_serving"] == compute(recipe(2, dry=[flour]))["per_serving"]


@pytest.mark.parametrize(
    "value, expected",
    [(4, 4), (4.0, 4), ("12", 12), (" 6 ", 6), (1, 1), (0, None), ("4 servings", None)],
)
def test_nutrition_serving_count(value, expected):
    assert serving_count(value) == expected


# ── Shown at label precision (21 CFR 101.9(c)) ───────────────────────────────


@pytest.mark.parametrize(
    "name, value, text",
    [
        # Calories: nearest 5 up to 50, nearest 10 above, under 5 is 0.
        ("kcal", 4.9, "0"),
        ("kcal", 5, "5"),
        ("kcal", 47.4, "45"),
        ("kcal", 47.5, "50"),
        ("kcal", 50, "50"),
        ("kcal", 54.9, "50"),
        ("kcal", 55, "60"),
        ("kcal", 301.6, "300"),
        ("kcal", 1063.4, "1060"),
        # Fat and saturated fat: halves under 5 g, whole grams from 5 g, under 0.5 g is 0.
        ("fat_g", 0.49, "0"),
        ("fat_g", 0.5, "0.5"),
        ("fat_g", 1.66, "1.5"),
        ("fat_g", 1.75, "2"),
        ("fat_g", 4.74, "4.5"),
        ("fat_g", 4.8, "5"),
        ("fat_g", 6.62, "7"),
        ("saturated_fat_g", 3.25049, "3.5"),
        ("saturated_fat_g", 0.2, "0"),
        ("saturated_fat_g", 12.4, "12"),
        # Sodium: nearest 5 mg up to 140, nearest 10 above, under 5 mg is 0.
        ("sodium_mg", 4.9, "0"),
        ("sodium_mg", 5, "5"),
        ("sodium_mg", 77.4, "75"),
        ("sodium_mg", 138, "140"),
        ("sodium_mg", 143, "140"),
        ("sodium_mg", 214, "210"),
        ("sodium_mg", 2695, "2700"),
        # Carbohydrate, fiber, sugars, protein: nearest gram, under 0.5 g is 0.
        ("carbohydrate_g", 55.4, "55"),
        ("carbohydrate_g", 0.49, "0"),
        ("carbohydrate_g", 0.5, "1"),
        ("fiber_g", 1.68, "2"),
        ("sugars_g", 20.9, "21"),
        ("protein_g", 5.17, "5"),
        ("protein_g", 0.3, "0"),
    ],
)
def test_nutrition_is_shown_the_way_a_nutrition_label_rounds(name, value, text):
    assert label_amount(name, value) == text
