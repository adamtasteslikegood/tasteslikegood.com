"""Checked food identities, portions and preparation boundaries for KAN-424."""

import json
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent))


def ingredient(name, amount=1, units="cup", notes=""):
    return {"name": name, "amount": amount, "units": units, "notes": notes}


def calculate(*lines, servings=1, **attrs):
    from services.nutrition.calculator import compute

    return compute({"servings": servings, "ingredients": {"main": list(lines)}, **attrs})


@pytest.mark.parametrize(
    "food,gtin,record,amount,units,expected",
    [
        ("panko", "041198004012", "2280188", 0.5, "cup", (32, 110.08, 49.92)),
        ("tamari_reduced", "075810023358", "2545334", 1, "tbsp", (17, 14.96, 709.92)),
        ("pearl_couscous", "0074401704232", "2570036", 0.25, "cup", (56, 199.92, 0)),
        ("dark_chocolate_chips", "020601418318", "2180075", 1, "tbsp", (14, 79.94, 0)),
        ("liquid_smoke", "0071053000019", "2616316", 1, "tsp", (4.5, 0, 9.99)),
        ("popcorn_kernels", "085239055168", "2635234", 2, "tbsp", (30, 110.1, 0)),
        ("oyster_sauce", "074261040105", "2028225", 2, "tsp", (10, 13.6, 330)),
        ("vegan_worcestershire", "011206004082", "1875429", 1, "tsp", (5, 5, 130)),
        ("dark_soy_sauce", "047834000097", "2441285", 1, "tbsp", (15, 10.05, 990)),
    ],
)
def test_new_labels_match_the_product_serving(food, gtin, record, amount, units, expected):
    from services.nutrition.tables import DATA_DIR, load_tables

    source = json.loads((DATA_DIR / "branded_foods.json").read_text())["foods"][record]
    assert source["gtin"] == gtin
    tables = load_tables()
    assert tables.foods[food].fdc_id == record
    name = next(name for name, match in tables.names.items() if match.food.key == food)
    result = calculate(ingredient(name, amount, units))
    line, facts = result["lines"][0], result["per_serving"]
    assert line["product"] == source["product"]
    assert (line.get("grams", line.get("ml")), facts["kcal"], facts["sodium_mg"]) == expected


@pytest.mark.parametrize(
    "line,record,grams",
    [
        (ingredient("Baking powder", 1, "tsp"), "172804", 4.6),
        (ingredient("Panko breadcrumbs", 1.5), "2280188", 96),
        (ingredient("Brown sugar", 0.25), "168833", 55),
        (ingredient("Brown sugar", 0.25, notes="unpacked"), "168833", 36.25),
        (ingredient("Brown sugar", 0.33, notes="lightly packed"), "168833", 72.6),
        (ingredient("Tamari or low-sodium soy sauce", 3, "Tbsp"), "172473", 42.6),
        (ingredient("Tamari (or Soy Sauce)", 2, "tablespoons"), "172473", 28.4),
        (ingredient("Soy sauce or tamari", 2, "Tbsp"), "172473", 28.4),
        (ingredient("Low-sodium tamari or soy sauce", 2, "Tbsp"), "172473", 28.4),
        (ingredient("Soy sauce", 1, "Tbsp"), "174277", 16),
        (ingredient("Tamari", 1, "Tbsp"), "174278", 18),
        (ingredient("Gluten-free tamari (or soy sauce)", 1, "Tbsp"), "2545334", 17),
        (ingredient("Tamari", 1, "tbsp", "low sodium"), "2545334", 17),
        (ingredient("Tamari", 1, "tbsp", "or low-sodium soy sauce"), "172473", 14.2),
        (ingredient("Soy sauce or tamari", 1, "tbsp", "tamari only"), "174278", 18),
        (ingredient("Low-sodium tamari or soy sauce", 1, "tbsp", "tamari only"), "2545334", 17),
        (ingredient("Soy sauce", 1, "tbsp", "Use tamari if gluten-free"), "174277", 16),
        (ingredient("Vegan mayonnaise", 0.25), "167695", 60),
        (ingredient("Vegan mayo", 0.25, notes="oil-based"), "167736", 59.75),
        (ingredient("Pickle relish", 1, "Tbsp"), "168561", 15),
        (ingredient("Firm tofu", 14, "oz", "pressed and crumbled"), "172475", 396.893),
        (ingredient("Firm tofu (calcium sulfate and nigari)", 14, "oz"), "172448", 396.893),
        (ingredient("Avocado", 1, "medium"), "171705", 201),
        (ingredient("Yams", 130, "g"), "170071", 130),
        (ingredient("Cooked rice", notes="Brown or white rice"), "169704", 202),
        (ingredient("Cooked white rice"), "168878", 158),
        (ingredient("Pickles", 0.5, notes="Sliced"), "168558", 77.5),
        (ingredient("Sliced pickles", 0.5), "168558", 77.5),
        (ingredient("Pickles", 0.5, notes="chopped"), "168558", 71.5),
        (ingredient("Unsweetened oat or almond milk", 2), "174832", 524),
        (ingredient("Unsweetened oat milk"), "2257046", 243),
        (ingredient("Plant milk", notes="almond, soy or oat"), "175215", 243),
        (ingredient("Plant milk (almond)"), "174832", 262),
        (ingredient("White sandwich bread", 8, "slices", "crusts removed"), "174924", 96),
        (ingredient("Sandwich bread", 6, "slices", "sourdough or hearty white"), "174924", 180),
        (ingredient("Bread", 8, "slices", "sourdough or whole grain recommended"), "172688", 256),
        (ingredient("Taco shells or flour tortillas", 6, "qty"), "172800", 77.4),
        (ingredient("Taco shells or flour tortillas", 6, "qty", "flour only"), "175037", 294),
        (ingredient("Flour tortillas", 6, "medium"), "175037", 294),
        (ingredient("Vegan dark chocolate chips", 2, "Tbsp"), "2180075", 28),
        (ingredient("Vegan chocolate chips", 0.5), "167976", 84),
        (ingredient("Vegan butter or refined coconut oil", 0.5), "2779028", 112),
        (ingredient("Melted refined coconut oil or olive oil", 0.25), "171413", 54),
        (ingredient("Neutral frying oil", 2, notes="for deep frying"), "172336", 43.6),
        (ingredient("Soybean oil", 2, notes="for deep frying"), "171411", 43.6),
        (ingredient("Organic stone-ground yellow cornmeal"), "169697", 122),
        (ingredient("Warm water or club soda", 2), "173647", 474),
        (ingredient("Club soda", 1, "fl oz"), "174842", 29.6),
        (ingredient("Israeli couscous", 1.5), "2570036", 336),
        (ingredient("Popcorn kernels", 1.5), "2635234", 360),
        (ingredient("Liquid smoke", 1, "tsp"), "2616316", 4.5),
        (ingredient("Vegan oyster sauce", 2, "Tbsp"), "2028225", 30),
        (ingredient("Capers", 10, "g", "not drained"), "172238", 10),
        (ingredient("Capers", 2, "tbsp", "drained but not rinsed"), "172238", 17.2),
        (ingredient("Chickpeas", 1, "can", "do not drain"), "175206", 448),
        (
            ingredient("Chickpeas", 1, "can", "drained and rinsed, not cooked further"),
            "173801",
            254,
        ),
        (ingredient("Cooked rice", 2, "cup", "day-old, not freshly cooked"), "168878", 316),
        (ingredient("White rice", 100, "g", "cooked, not rinsed"), "168878", 100),
        (ingredient("Firm tofu", 200, "g", "not drained"), "172475", 200),
    ],
)
def test_food_and_portion_are_picked_together(line, record, grams):
    result = calculate(line)
    assert result["status"] == "ok", result
    counted = result["lines"][0]
    assert (counted["fdc_id"], counted["grams"]) == (record, grams)


def test_combined_choices_sum_the_unrounded_ingredients_before_dividing():
    result = calculate(
        ingredient("Tamari or soy sauce", 2, "tbsp"),
        ingredient("Vegan mayo", 0.25),
        ingredient("Firm tofu", 14, "oz"),
        servings=4,
    )
    shoyu, mayo, tofu = 0.284, 0.6, 14 * 28.349523125 / 100
    expected = {
        "kcal": (57 * shoyu + 322 * mayo + 144 * tofu) / 4,
        "protein_g": (9.05 * shoyu + 5.95 * mayo + 17.27 * tofu) / 4,
        "fat_g": (0.3 * shoyu + 31.79 * mayo + 8.72 * tofu) / 4,
        "saturated_fat_g": (0.035 * shoyu + 2.921 * mayo + 1.261 * tofu) / 4,
        "carbohydrate_g": (5.59 * shoyu + 3.06 * mayo + 2.78 * tofu) / 4,
        "fiber_g": (0.7 * shoyu + 1.1 * mayo + 2.3 * tofu) / 4,
        "sodium_mg": (3598 * shoyu + 773 * mayo + 14 * tofu) / 4,
    }
    assert result["per_serving"] == pytest.approx(expected, abs=0.00005)
    assert "sugars_g" not in result["per_serving"]


@pytest.mark.parametrize(
    "line,record,ml,sodium",
    [
        (ingredient("Vegan Worcestershire sauce", 1, "Tbsp"), "1875429", 15, 390),
        (ingredient("Dark soy sauce", 1.5, "Tbsp"), "2441285", 22.5, 1485),
    ],
)
def test_product_volume_is_not_a_weight(line, record, ml, sodium):
    result = calculate(line)
    counted = result["lines"][0]
    assert (counted["fdc_id"], counted["ml"]) == (record, ml)
    assert "grams" not in counted
    assert result["per_serving"]["sodium_mg"] == sodium
    assert calculate({**line, "units": "g"})["status"] == "skipped"


def test_full_measured_additions_and_starting_volume_are_not_lost():
    result = calculate(
        ingredient(
            "Melted refined coconut oil or olive oil",
            0.25,
            notes="plus 1 additional tablespoon for greasing skillet",
        ),
        ingredient(
            "Apple cider", 0.25, notes="Simmered and reduced from 1/2 cup for stronger flavor"
        ),
    )
    oil, cider = result["lines"]
    assert oil["grams"] == 67.5 and "1 tbsp" in oil["note"]
    assert cider["grams"] == 124 and "1/2 cup" in cider["note"]
    assert result["per_serving"]["kcal"] == pytest.approx(0.675 * 884 + 1.24 * 46)


def test_extra_spray_keeps_the_measured_oil_and_the_approved_allowance():
    result = calculate(ingredient("Olive oil", 1, "Tbsp", "plus extra for brushing or spraying"))
    line = result["lines"][0]
    assert (line["food"], line["grams"]) == ("olive_oil", 15.75)
    assert "1/2 tsp" in line["note"]
    extra = ingredient("Vegetable oil", 2, "Tbsp", "plus extra to grease the steamer")
    assert calculate(extra)["status"] == "skipped"


def test_dry_package_and_borrowed_cup_weights_are_identifiable():
    result = calculate(
        ingredient("Black beans", 1.5, "cups", "rinsed and drained"),
        ingredient("Oat milk", 1, "cup"),
        ingredient("Chickpeas", 1, "can (15 oz)", "drained and rinsed"),
    )
    beans, milk, chickpeas = result["lines"]
    assert "173735" in beans["portion"] and "172 g" in beans["portion"]
    assert "175215" in milk["portion"] and "243 g" in milk["portion"]
    assert chickpeas["grams"] == pytest.approx(241.113)


@pytest.mark.parametrize(
    "context",
    [
        {"tags": ["gluten-free"]},
        {"tags": ["GF"]},
        {"name": "Wheat-free tofu tacos"},
        {"description": "A gluten-free dinner"},
        {"description": "A gluten-free option for dinner."},
        {"name": "Tofu tacos (no wheat)"},
    ],
)
def test_wheat_free_sauce_never_uses_shoyu(context):
    result = calculate(ingredient("Soy sauce or tamari", 2, "Tbsp"), **context)
    assert result["lines"][0]["fdc_id"] == "2545334"
    assert result["per_serving"]["sodium_mg"] == 1419.84
    assert "fiber_g" not in result["per_serving"] and "sugars_g" not in result["per_serving"]
    assert calculate(ingredient("Soy sauce", 1, "tbsp"), **context)["status"] == "skipped"
    direct = calculate(ingredient("Tamari", 1, "Tbsp"), **context)
    assert direct["lines"][0]["fdc_id"] == "174278"


def test_non_wheat_and_non_nut_choices_respect_the_permitted_branches():
    milk = ingredient("Unsweetened oat or almond milk", 2)
    assert calculate(milk, tags=["nut-free"])["lines"][0]["food"] == "oat_milk"
    taco = calculate(
        ingredient("Cooked brown or green lentils", 1.5, notes="Canned or pre-cooked"),
        ingredient("Cooked rice", notes="Brown or white rice"),
        ingredient("Soy sauce or tamari", 2, "Tbsp"),
        tags=["gluten-free"],
    )
    assert [(line["food"], line["grams"]) for line in taco["lines"]] == [
        ("lentils_cooked", 297),
        ("rice_brown_cooked", 202),
        ("tamari_reduced", 34),
    ]


@pytest.mark.parametrize(
    "name,notes,food",
    [
        ("Sweet potatoes", "peeled and cubed", "sweet_potato"),
        ("Sweet potato", "diced", "sweet_potato"),
        ("Pineapple", "diced", "pineapple"),
        ("Yam", "peeled and cut into 1-inch chunks", "yam"),
        ("Firm tofu", "drained and cut into 3/4-inch cubes", "tofu_firm"),
        ("Sun-dried tomatoes packed in oil", "drained and chopped", "sun_dried_tomatoes_oil"),
        ("Green chilies", "diced", "green_chili"),
        ("Green chilies", "seeded and minced", "green_chili"),
        ("Green chilies", "stemmed, seeded and cut in half", "green_chili"),
        ("Green chili", "finely minced, optional for heat", "green_chili"),
        ("Green chilies", "canned, diced", "green_chiles_canned"),
        ("Green chilies", "diced, canned", "green_chiles_canned"),
        ("Canned green chilies", "finely chopped", "green_chiles_canned"),
    ],
)
def test_cut_notes_preserve_the_measured_preparation(name, notes, food):
    result = calculate(ingredient(name, 100, "g", notes))
    assert result["status"] == "ok"
    assert (result["lines"][0]["food"], result["lines"][0]["grams"]) == (food, 100)
    if food == "green_chiles_canned":
        assert result["per_serving"]["sodium_mg"] == 397


@pytest.mark.parametrize(
    "line,food,grams",
    [
        (ingredient("Sweet potatoes", 2, "qty", "medium, peeled and cubed"), "sweet_potato", 260),
        (
            ingredient("Chickpeas", 1, "can", "drained, rinsed, and patted dry"),
            "chickpeas_drained",
            254,
        ),
        (
            ingredient("Chickpeas", 1, "can", "15 oz, drained and rinsed"),
            "chickpeas_drained",
            241.113,
        ),
        (
            ingredient("Chickpeas", 1, "can", "14.5 oz, drained"),
            "chickpeas_drained",
            round(14.5 * 28.349523125 * 0.567, 3),
        ),
        (ingredient("Chickpeas", 2, "cans (400 g)", "drained"), "chickpeas_drained", 453.6),
        (ingredient("Black beans", notes="cooked"), "black_beans_cooked", 172),
        (ingredient("Dill pickles", notes="thinly sliced"), "dill_pickles_sliced", 155),
        (ingredient("Dill pickles", notes="finely diced"), "dill_pickles", 143),
        (ingredient("Vegan butter", 1, "tbsp", "cold, cubed"), "vegan_butter", 14),
        (ingredient("Soy milk", notes="chilled"), "soy_milk", 243),
        (ingredient("Almond milk", notes="lukewarm"), "almond_milk", 262),
        (ingredient("Olive oil spray", 1, "can", "4 oz, for baking"), "olive_oil", 2.25),
        (ingredient("Olive oil spray", 1, "can (4 oz)", "for baking"), "olive_oil", 2.25),
    ],
)
def test_preparation_preserves_the_verified_portion(line, food, grams):
    result = calculate(line)
    assert result["status"] == "ok"
    assert (result["lines"][0]["food"], result["lines"][0]["grams"]) == (food, grams)


@pytest.mark.parametrize("unit", ["can (4 oz)", "cans (4 oz)", "tin (4 oz)"])
def test_can_weight_selects_the_canned_food_without_a_note(unit):
    result = calculate(ingredient("Green chilies", 1, unit))
    assert result["lines"][0]["food"] == "green_chiles_canned"
    assert result["per_serving"]["sodium_mg"] == round(4 * 28.349523125 * 3.97, 4)


@pytest.mark.parametrize("note", ["Use tamari if gluten-free", "Use tamari for gluten-free"])
@pytest.mark.parametrize(
    "name,food",
    [
        ("Soy sauce", "soy_sauce"),
        ("Dark soy sauce", "dark_soy_sauce"),
        ("Soy sauce or tamari", "soy_sauce_low_sodium"),
    ],
)
def test_tamari_substitution_requires_the_dietary_condition(name, food, note):
    line = ingredient(name, 1, "tbsp", note)
    assert calculate(line)["lines"][0]["food"] == food
    assert calculate(line, tags=["gluten-free"])["lines"][0]["food"] == "tamari_reduced"


@pytest.mark.parametrize(
    "name,notes,food",
    [
        ("Plant milk", "no oat", "soy_milk"),
        ("Plant milk", "without oat", "soy_milk"),
        ("Unsweetened oat or almond milk", "oat preferred", "oat_milk"),
        ("Unsweetened oat or almond milk", "no almond", "oat_milk"),
        ("Unsweetened oat or almond milk", "without oat", "almond_milk"),
    ],
)
def test_milk_exclusions_and_preferences_are_not_extra_options(name, notes, food):
    assert calculate(ingredient(name, notes=notes))["lines"][0]["food"] == food


@pytest.mark.parametrize(
    "text",
    [
        "Easily made gluten-free by swapping the pasta.",
        "Make it gluten-free with rice noodles.",
        "This is not gluten-free.",
        "A gluten-free option is to omit the pasta.",
        "Can easily be made gluten-free.",
        "Can be adapted to be gluten-free.",
        "For a gluten-free version, use rice noodles.",
    ],
)
def test_conditional_prose_does_not_override_declared_diet(text):
    line = ingredient("Soy sauce or tamari", 1, "tbsp")
    assert calculate(line, description=text)["lines"][0]["food"] == "soy_sauce_low_sodium"
    assert calculate(line, description=text, tags=["GF"])["lines"][0]["food"] == "tamari_reduced"


@pytest.mark.parametrize(
    "diet,names",
    [
        (
            "gluten-free",
            [
                "Plain breadcrumbs",
                "Burger buns",
                "Couscous",
                "Rye bread",
                "Beer",
                "Light beer",
                "Non-alcoholic beer",
                "Vegan deli slices",
                "Vegan gnocchi",
                "Vegan sausage",
                "Vegan hot dogs",
            ],
        ),
        (
            "soy-free",
            [
                "Oil-based vegan mayo",
                "Vegan ricotta",
                "Vegan cream cheese",
                "Vegan marshmallows",
                "Vegan mini marshmallows",
                "Vegan deli slices",
                "Seitan",
                "Vegan sausage",
                "Vegan hot dogs",
                "Vegan sour cream",
                "Vegetable shortening",
                "Semisweet chocolate chips",
            ],
        ),
    ],
)
def test_declared_restrictions_reject_conflicting_or_unverified_products(diet, names):
    for name in names:
        line = ingredient(name, 100, "g")
        assert calculate(line)["status"] == "ok", name
        assert calculate(line, tags=[diet])["status"] == "skipped", name


@pytest.mark.parametrize(
    "line",
    [
        ingredient("Sweet potato", 100, "g", "peeled and cooked"),
        ingredient("Sweet potato", 100, "g", "half"),
        ingredient("Green chilies", 100, "g", "canned or fresh, diced"),
        ingredient("Canned green chilies", 100, "g", "diced, drained"),
        ingredient("Firm tofu", 100, "g", "cut into 1-inch cubes and fried"),
        ingredient("Oat milk", 1, "cup", "without oat"),
        ingredient("White rice", 100, "g", "dry, not rinsed or partially cooked"),
        ingredient("White rice", 100, "g", "dry, not rinsed, drained or cooked in advance"),
        ingredient("White rice", 100, "g", "aint cooked yet"),
        ingredient("White rice", 100, "g", "hasn’t been cooked"),
        ingredient("White rice (dry)", 100, "g", "cooked"),
        ingredient("Cooked white rice", 100, "g", "dry weight"),
        ingredient("Sweet potato puree", notes="raw, not rinsed or cooked"),
        ingredient("Chickpeas", 1, "can", "not cooked or even drained, include all the liquid"),
        ingredient("Chickpeas", 1, "can", "predrained, do not rinse or drain again"),
        ingredient("Chickpeas (predrained)", 1, "can", "do not drain again"),
        ingredient("Chickpeas (solids only)", 1, "can", "not rinsed"),
        ingredient("Chickpeas (liquid discarded)", 1, "can", "not rinsed"),
        ingredient("Chickpeas", 1, "can", "haven’t been drained"),
        ingredient("Chickpeas", 1, "can", "drained and rinsed; don’t drain the tomatoes"),
        ingredient("Chickpeas", 1, "can", "avoid crushing the drained and rinsed beans"),
        ingredient("Chickpeas", 1, "can", "don❜t drain"),
        ingredient("Chickpeas", 1, "can", "un‑drained, keep the liquid"),
        ingredient("Chickpeas", 1, "can", "avoid the temptation to drain; keep the liquid"),
        ingredient("Chickpeas", 1, "can", "drain? no, include all the liquid"),
        ingredient("Drained chickpeas", notes="not rinsed"),
        ingredient("Chickpeas", 15, "oz", "drained and rinsed"),
        ingredient("Cooked brown lentils", 1.5, notes="Canned, rinsed and drained"),
        ingredient("Black beans", 1.5, notes="Cooked and rinsed (about one 15oz can)"),
        ingredient("Caper brine", 1, "tsp"),
        ingredient("Capers", 1, "tbsp", "not drained, include brine"),
        ingredient("Canned pineapple chunks", notes="in heavy syrup"),
        ingredient("Canned pineapple chunks", 1, "can (20 oz)"),
        ingredient("Pineapple", 1, "can (20 oz)"),
        ingredient("Pineapple chunks", 1, "can (20 oz)", "drained"),
        ingredient("Capers", 1, "can (4 oz)"),
        ingredient("Green chilies", 1, "can (4 oz)", "fresh"),
        ingredient("Green chilies", 1, "can (0 oz)"),
        ingredient("Sun-dried tomatoes packed in oil", 1, "can (12 oz)", "drained"),
        ingredient("Black beans", 1, "can (15 oz)", "cooked"),
        ingredient("Chickpeas", 1, "can", "15 oz, not drained and rinsed"),
        ingredient("Chickpeas", 1, "can", "drained and rinsed or dry"),
        ingredient("Dill pickles", notes="thinly sliced or diced"),
        ingredient("Lasagna noodles", 12, "qty", "oven-ready or pre-boiled according to package"),
        ingredient("Wheat lo mein noodles", 8, "oz", "or any Asian wheat/rice noodles of choice"),
        ingredient("Full-fat coconut cream", notes="chilled solid part only"),
        ingredient("Yams", 2, "qty"),
        ingredient("Sourdough bread", 4, "slices", "crusts removed"),
        ingredient("Vegan mayonnaise (specific unmapped brand)", 1, "tbsp"),
        ingredient("Vegan mayonnaise", notes="not made with tofu"),
        ingredient("Vegan butter (soy free buttery sticks)", 2, "tbsp"),
        ingredient("Vegan butter (Miyoko’s)", 2, "tbsp"),
        ingredient("Vegan dark chocolate chips (85% cacao)", 2, "tbsp"),
        ingredient("Soy sauce or tamari", 1, "tbsp", "not low sodium"),
        ingredient("Soy sauce", 1, "tbsp", "without wheat"),
        ingredient("Tamari or soy sauce", 1, "tbsp", "no tamari or soy"),
        ingredient("Panko breadcrumbs (gluten-free)", 1),
        ingredient("Plant milk", 1, notes="rice milk only"),
        ingredient("Plant milk (Oatly)", 1),
        ingredient("Packed brown sugar", 0.5, notes="unpacked"),
        ingredient("Pickles", 0.5, notes="bread and butter"),
        ingredient("Taco shells or flour tortillas", 6, "qty", "jumbo whole-wheat wraps only"),
        ingredient("Firm tofu", 1, "block (14 oz)", "extra firm"),
        ingredient("Baking powder (aluminum-free single acting)", 1, "tsp"),
        ingredient("Neutral oil", 1, notes="sunflower oil only"),
        ingredient("Vegetable oil", 1, notes="not canola"),
        ingredient("Neutral oil", 1, notes="avoid canola"),
        ingredient("Bread", 1, "slice", "rye only"),
        ingredient("Liquid smoke", 1, "tsp", "mesquite only"),
        ingredient("Vegan Worcestershire sauce", 1, "tsp", "gluten-free version"),
        ingredient("Olive oil", 1, "cup", "plus 2 tablespoons for serving"),
        ingredient("Apple cider", 1, notes="reduced from 1/0 cup"),
    ],
)
def test_unverified_preparation_or_portion_withholds_the_entire_recipe(line):
    result = calculate(ingredient("Salt", 1, "tsp"), line)
    assert result["status"] == "skipped"
    assert result["reasons"][0]["ingredient"] == line["name"]
    assert "per_serving" not in result


@pytest.mark.parametrize(
    "line,food,grams",
    [
        (ingredient("Parboiled rice", notes="rinsed"), "rice_parboiled_dry", 185),
        (ingredient("Jasmine white rice", 1.5, notes="Rinsed well"), "rice_white_dry", 277.5),
        (ingredient("Brown lentils", 1.5, notes="Cooked and well-drained"), "lentils_cooked", 297),
        (
            ingredient(
                "Dry Great Northern beans", 1, "lb", "rinsed and sorted; or cannellini beans"
            ),
            "great_northern_dry",
            453.592,
        ),
        (
            ingredient("Dried chickpeas", notes="Soaked overnight (do not use canned)"),
            "chickpeas_dry",
            200,
        ),
        (ingredient("Fettuccine", 12, "oz", "vegan/egg-free"), "pasta_dry", 340.194),
        (ingredient("Rigatoni pasta (uncooked)", 32, "oz"), "pasta_dry", 907.185),
        (
            ingredient("Wide rice noodles", 8, "oz", "dry weight; wide stick noodles"),
            "rice_noodles_dry",
            226.796,
        ),
        (ingredient("Capers", 2, "tbsp", "drained and coarsely chopped"), "capers", 17.2),
        (
            ingredient("Garlic", 2, "cloves", "add to a non-stick pan and cook until fragrant"),
            "garlic",
            6,
        ),
    ],
)
def test_measured_primaries_and_staple_defaults_keep_their_basis(line, food, grams):
    result = calculate(line)
    assert result["status"] == "ok", result
    counted = result["lines"][0]
    assert (counted["food"], counted["grams"]) == (food, grams)
