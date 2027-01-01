"""The declared nutrition tables and their pins (KAN-424).

The figures a recipe page shows are only as good as these files, so the tests
hold them to what was decided on KAN-424: the two FoodData Central files and
their checksums, the hand-pinned Branded records, the vague-amount allowance,
and a map in which every name, portion and food resolves.
"""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))

from services.nutrition import tables as nutrition_tables  # noqa: E402
from services.nutrition.tables import (  # noqa: E402
    DATA_DIR,
    NUTRIENTS,
    TableError,
    load_tables,
    normalise_name,
)


def _json(name):
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


def _build_script():
    spec = importlib.util.spec_from_file_location(
        "build_nutrition_table", ROOT / "scripts" / "build_nutrition_table.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nutrition_tables_load_and_every_reference_resolves():
    tables = load_tables()

    assert len(tables.foods) > 200
    assert len(tables.names) > 600
    for food in tables.foods.values():
        assert bool(food.per_100g) != bool(food.per_100ml), food.key
        nutrients = food.per_100g or food.per_100ml or {}
        assert "kcal" in nutrients, food.key
        assert set(nutrients) <= set(NUTRIENTS), food.key
        assert all(grams > 0 for grams in food.portions.values()), food.key
        assert food.grams_per_ml is None or 0.01 < food.grams_per_ml < 2, food.key


def test_nutrition_source_files_are_pinned_by_name_and_checksum():
    sources = {s["data_type"]: s for s in _json("fdc_foods.json")["sources"]}

    assert sources["sr_legacy_food"]["file"] == "FoodData_Central_sr_legacy_food_csv_2018-04.zip"
    assert sources["sr_legacy_food"]["sha256"] == (
        "b80817294b8850530aaedf2e515c02593b1824f763a0ff356e5c2081643e6fd0"
    )
    assert sources["sr_legacy_food"]["release"] == "2018-04"
    assert sources["foundation_food"]["file"] == (
        "FoodData_Central_foundation_food_csv_2026-10-29.zip"
    )
    assert sources["foundation_food"]["sha256"] == (
        "c3158a5d1b758f56ef20ec76d93603d2bf872e739d51f5f3079e3ef46181351a"
    )
    assert sources["foundation_food"]["release"] == "2026-10"
    assert _json("fdc_foods.json")["licence"].startswith("CC0 1.0")
    # The committed table is what the build script pins, not an edited copy.
    assert _json("fdc_foods.json")["sources"] == _build_script().SOURCES


def test_nutrition_built_table_holds_exactly_the_foods_the_map_names():
    built = _json("fdc_foods.json")["foods"]

    assert set(built) == _build_script().wanted_ids()
    assert {food["data_type"] for food in built.values()} == {"sr_legacy_food", "foundation_food"}
    # SR Legacy is the main table; Foundation Foods only fills gaps.
    foundation = [f for f in built.values() if f["data_type"] == "foundation_food"]
    assert len(foundation) < len(built) / 10


def test_nutrition_pinned_branded_records_carry_id_gtin_date_and_values():
    branded = _json("branded_foods.json")["foods"]

    assert set(branded) == {
        "2486564",
        "2779028",
        "2756833",
        "2438556",
        "2053512",
        "2020039",
        "2632223",
        "2391027",
        "2663629",
        "2665693",
        "2632546",
        "2665613",
        "2561120",
        "2271033",
        "2280188",
        "2545334",
        "2570036",
        "2180075",
        "2616316",
        "2635234",
        "2028225",
        "1875429",
        "2441285",
    }
    for fdc_id, record in branded.items():
        assert record["data_type"] == "branded", fdc_id
        assert record["brand"] and record["product"].startswith(record["brand"]), fdc_id
        assert re.fullmatch(r"\d{12,14}", record["gtin"]), fdc_id
        assert re.fullmatch(r"20\d\d-\d\d-\d\d", record["published"]), fdc_id
        if fdc_id == "2616316":
            assert record["per_100g"] == {
                "kcal": 0,
                "protein_g": 0,
                "fat_g": 0,
                "saturated_fat_g": 0,
                "carbohydrate_g": 0,
                "fiber_g": 0,
                "sugars_g": 0,
                "sodium_mg": 222,
            }
        else:
            assert (record.get("per_100g") or record["per_100ml"])["kcal"] > 0, fdc_id
    bragg, earth_balance = branded["2486564"], branded["2779028"]
    assert (bragg["brand"], bragg["gtin"], bragg["published"]) == (
        "Bragg",
        "074305066054",
        "2023-02-16",
    )
    assert bragg["per_100g"] == {
        "kcal": 400.0,
        "protein_g": 50.0,
        "fat_g": 0.0,
        "carbohydrate_g": 30.0,
        "fiber_g": 20.0,
        "sodium_mg": 200.0,
    }
    assert (earth_balance["brand"], earth_balance["gtin"], earth_balance["published"]) == (
        "Earth Balance",
        "00033776011772",
        "2026-10-22",
    )
    assert earth_balance["per_100g"]["kcal"] == 714.0
    assert earth_balance["per_100g"]["fat_g"] == pytest.approx(78.6, abs=0.05)
    assert earth_balance["per_100g"]["saturated_fat_g"] == pytest.approx(21.4, abs=0.05)
    assert earth_balance["per_100g"]["sodium_mg"] == 750.0


def test_nutrition_pinned_brands_match_their_labels():
    """The label on the jar: Bragg 2 tbsp (10 g) = 40 kcal; Earth Balance 1 tbsp (14 g) = 100."""
    tables = load_tables()
    yeast = tables.match("nutritional yeast").food
    butter = tables.match("vegan butter").food

    assert (yeast.fdc_id, butter.fdc_id) == ("2486564", "2779028")
    tbsp = tables.units["tbsp"].factor
    assert yeast.grams_per_ml * tbsp * 2 == pytest.approx(10.0)
    assert yeast.per_100g["kcal"] * 0.10 == pytest.approx(40)
    assert yeast.per_100g["protein_g"] * 0.10 == pytest.approx(5)
    assert yeast.per_100g["sodium_mg"] * 0.10 == pytest.approx(20)
    assert butter.volume_grams["tbsp"] == 14.0
    assert butter.per_100g["kcal"] * 0.14 == pytest.approx(100, abs=0.5)
    assert butter.per_100g["fat_g"] * 0.14 == pytest.approx(11, abs=0.05)
    assert butter.per_100g["sodium_mg"] * 0.14 == pytest.approx(105)


def test_nutrition_brands_picked_on_kan_424_match_their_labels():
    """Each label serving, from the pinned record: grams per serving times the per-100 g value."""
    tables = load_tables()
    cup, tbsp = tables.units["cup"].factor, tables.units["tbsp"].factor

    cheddar = tables.match("vegan cheddar cheese").food
    assert (cheddar.fdc_id, cheddar.product) == ("2756833", "Daiya Cheddar Style Shreds")
    assert cheddar.grams_per_ml * cup / 4 == pytest.approx(30)  # 1/4 cup = 30 g = 80 kcal
    assert cheddar.per_100g["kcal"] * 0.30 == pytest.approx(80, abs=0.2)
    assert cheddar.portions == {"slice": 22.0}
    assert tables.match("Vegan cheddar slices").food is cheddar

    cream_cheese = tables.match("vegan cream cheese").food
    assert cream_cheese.fdc_id == "2438556"
    assert cream_cheese.product == "Tofutti Better Than Cream Cheese Plain"
    assert cream_cheese.grams_per_ml * tbsp * 2 == pytest.approx(30)  # 2 Tbsp = 30 g = 60 kcal
    assert cream_cheese.per_100g["kcal"] * 0.30 == pytest.approx(60)

    marshmallows = tables.match("vegan marshmallows").food
    minis = tables.match("vegan mini marshmallows").food
    assert (marshmallows.fdc_id, minis.fdc_id) == ("2053512", "2020039")
    assert marshmallows.portions == {"each": 14.0, "large": 14.0}  # 2 pieces = 28 g = 100 kcal
    assert marshmallows.per_100g["kcal"] * 0.28 == pytest.approx(100, abs=0.1)
    # The label gives 18 pieces = 28 g and no cup: a cup of minis has no declared weight.
    assert minis.grams_per_ml is None and minis.portions == {}

    deli = tables.match("vegan deli turkey slices").food
    assert (deli.fdc_id, deli.product) == ("2632223", "Tofurky Roasted Turk'y Deli Slices")
    assert deli.portions == {"slice": pytest.approx(10.4)}  # about 5 slices = 52 g = 100 kcal
    assert deli.per_100g["kcal"] * 0.52 == pytest.approx(100, abs=0.2)
    assert deli.per_100g["protein_g"] * 0.52 == pytest.approx(13)


@pytest.mark.parametrize(
    "name",
    [
        "vegan cheese slices",
        "vegan parmesan cheese",
        "vegan cheese",
        "butter",
        "cheddar cheese",
        "cream cheese",
        "marshmallows",
        "turkey slices",
    ],
)
def test_nutrition_products_with_no_chosen_brand_are_not_mapped(name):
    """A product is counted only against a brand Adam picked on KAN-424; the rest fail closed."""
    assert load_tables().match(name) is None


def test_nutrition_vague_amount_table_is_the_signed_off_allowance():
    table = _json("vague_amounts.json")

    assert "KAN-424" in table["sign_off"] and "11618" in table["sign_off"]
    rules = {rule["id"]: rule for rule in table["rules"]}
    eighth = {"amount": 0.125, "unit": "tsp"}
    assert rules["salt-pinch"] == {
        "id": "salt-pinch",
        "units": ["pinch", "dash"],
        "group": "salt",
        "counts_as": {**eighth, "per": "each"},
    }
    assert rules["salt-to-taste"]["counts_as"] == {**eighth, "per": "serving"}
    assert rules["cooking-spray"]["group"] == "oil"
    assert rules["cooking-spray"]["counts_as"] == {"amount": 0.5, "unit": "tsp", "per": "line"}
    assert rules["herb-or-spice"]["counts_as"] is None
    assert set(rules) == {"salt-pinch", "salt-to-taste", "cooking-spray", "herb-or-spice"}
    # 1/8 tsp of table salt is 0.75 g and 1/2 tsp is 2.5 ml.
    tables = load_tables()
    assert tables.foods["salt"].volume_grams["tsp"] * 0.125 == pytest.approx(0.75)
    assert tables.units["tsp"].factor * 0.5 == pytest.approx(2.5, abs=0.04)


def test_nutrition_unit_table_uses_us_measures_and_exact_weights():
    units = load_tables().units

    assert units["oz"].factor == pytest.approx(28.3495, abs=1e-4)
    assert units["lb"].factor == pytest.approx(453.592, abs=1e-3)
    assert units["cup"].factor / units["tbsp"].factor == pytest.approx(16)
    assert units["tbsp"].factor / units["tsp"].factor == pytest.approx(3)
    assert units["cups"] == units["cup"] and units["teaspoons"] == units["tsp"]
    assert (units["qty"].kind, units["qty"].name) == ("count", "each")
    assert (units["cloves"].kind, units["cloves"].name) == ("count", "clove")
    assert units["to taste"].kind == "vague" and units["pinch"].kind == "vague"
    assert load_tables().unit("  TBSP ") == units["tbsp"]
    assert load_tables().unit("handful") is None


def test_nutrition_stand_ins_are_declared_not_silent():
    tables = load_tables()

    for name, label in [
        ("unsweetened plant milk", "unsweetened soy milk"),
        ("vegan mayonnaise", "tofu-based mayonnaise"),
        ("liquid smoke", "hickory liquid smoke"),
        ("kala namak (black salt)", "table salt"),
        ("panko breadcrumbs", "plain panko bread crumbs"),
    ]:
        match = tables.match(name)
        assert match is not None and match.stand_in, name
        assert match.food.label == label
    assert not tables.match("unsweetened soy milk").stand_in
    assert not tables.match("vegan butter").stand_in  # a pinned brand, not a stand-in


def test_nutrition_declared_weights_say_where_they_come_from():
    foods = _json("ingredient_map.json")["foods"]
    declared = [
        ref
        for food in foods.values()
        for ref in [food.get("volume"), *(food.get("portions") or {}).values()]
        if isinstance(ref, dict)
    ]

    assert declared
    assert all(ref["g"] > 0 and "FoodData Central" in ref["source"] for ref in declared)


def test_nutrition_drained_share_of_a_can_comes_from_two_fdc_portions():
    """SR Legacy: one can of chickpeas is 448 g in all and 254 g drained and rinsed."""
    tables = load_tables()
    spec = _json("ingredient_map.json")["foods"]["chickpeas_canned"]
    canned = tables.foods["chickpeas_canned"]

    assert (canned.fdc_id, canned.canned) == ("175206", True)
    assert canned.portions["can"] == 448
    assert tables.foods[canned.drained_food].portions["can"] == 254
    assert canned.drained_share == pytest.approx(254 / 448, abs=0.0005)
    assert "FoodData Central" in spec["drained"]["source"]
    shares = [f for f in tables.foods.values() if f.drained_share is not None]
    assert [f.key for f in shares] == ["chickpeas_canned"]


def test_nutrition_low_sodium_and_unsalted_foods_are_their_own_records():
    tables = load_tables()

    assert tables.match("low sodium vegetable broth").food.fdc_id == "2271033"
    assert tables.match("unsalted vegan butter") is None
    assert tables.match("low sodium soy sauce").food.fdc_id == "172473"
    assert tables.match("unsalted peanut butter").food.fdc_id == "172470"
    regular, unsalted = tables.foods["peanut_butter"], tables.foods["peanut_butter_unsalted"]
    assert regular.per_100g["sodium_mg"] > 20 * unsalted.per_100g["sodium_mg"]


def test_nutrition_name_normalisation():
    ignored = load_tables().ignored_words
    assert normalise_name("  Extra-Firm TOFU (pressed) ", ignored) == "extra firm tofu"
    assert normalise_name("Jalapeño", ignored) == "jalapeno"
    assert normalise_name("Organic Pure Maple Syrup", ignored) == "maple syrup"
    assert normalise_name("Finely chopped fresh cilantro", ignored) == "fresh cilantro"
    assert normalise_name(None, ignored) == ""
    assert normalise_name(42, ignored) == ""


def _broken(monkeypatch, tmp_path, name, change):
    for file in nutrition_tables.DATA_FILES:
        (tmp_path / file).write_text((DATA_DIR / file).read_text(encoding="utf-8"), "utf-8")
    data = json.loads((tmp_path / name).read_text(encoding="utf-8"))
    change(data)
    (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(nutrition_tables, "DATA_DIR", tmp_path)
    load_tables.cache_clear()


@pytest.fixture
def fresh_tables():
    yield
    load_tables.cache_clear()


def test_nutrition_map_naming_a_missing_food_is_refused(monkeypatch, tmp_path, fresh_tables):
    _broken(
        monkeypatch,
        tmp_path,
        "ingredient_map.json",
        lambda m: m["foods"]["salt"].update(fdc_id=1),
    )
    with pytest.raises(TableError, match="neither food table"):
        load_tables()


def test_nutrition_map_naming_a_missing_portion_is_refused(monkeypatch, tmp_path, fresh_tables):
    _broken(
        monkeypatch,
        tmp_path,
        "ingredient_map.json",
        lambda m: m["foods"]["garlic"]["portions"].update(clove="1 bulb"),
    )
    with pytest.raises(TableError, match="no portion '1 bulb'"):
        load_tables()


def test_nutrition_map_naming_an_undeclared_drained_food_is_refused(
    monkeypatch, tmp_path, fresh_tables
):
    _broken(
        monkeypatch,
        tmp_path,
        "ingredient_map.json",
        lambda m: m["foods"]["chickpeas_canned"]["drained"].update(food="chickpeas_dried_out"),
    )
    with pytest.raises(TableError, match="drained form"):
        load_tables()


@pytest.mark.parametrize("share", [0, 1.2, -0.5])
def test_nutrition_map_with_an_impossible_drained_share_is_refused(
    monkeypatch, tmp_path, fresh_tables, share
):
    _broken(
        monkeypatch,
        tmp_path,
        "ingredient_map.json",
        lambda m: m["foods"]["chickpeas_canned"]["drained"].update(share=share),
    )
    with pytest.raises(TableError, match="drained form"):
        load_tables()


def test_nutrition_map_with_one_name_on_two_foods_is_refused(monkeypatch, tmp_path, fresh_tables):
    _broken(
        monkeypatch,
        tmp_path,
        "ingredient_map.json",
        lambda m: m["foods"]["water"]["names"].append("Salt"),
    )
    with pytest.raises(TableError, match="already mapped"):
        load_tables()


def test_nutrition_tables_version_changes_with_any_table(monkeypatch, tmp_path, fresh_tables):
    before = load_tables().version
    _broken(
        monkeypatch,
        tmp_path,
        "vague_amounts.json",
        lambda v: v["rules"][0]["counts_as"].update(amount=0.25),
    )

    assert load_tables().version != before
