"""The skipped-recipe report: scripts/recipe_nutrition_report.py (KAN-424).

The charter: a recipe that emits no nutrition is reported with its reason.
"""

import importlib.util
import json
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.recipe_nutrition import RecipeNutrition  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location(
        "recipe_nutrition_report", ROOT / "scripts" / "recipe_nutrition_report.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = _load()


def ing(name, amount, units, notes=None):
    line = {"name": name, "amount": amount, "units": units}
    if notes:
        line["notes"] = notes
    return line


FLOUR = ing("All-purpose flour", 1, "cup")
RECIPES = {
    "flatbread": {"servings": 4, "ingredients": {"dry": [FLOUR, ing("Salt", 1, "tsp")]}},
    "loaded-nachos": {
        "servings": 4,
        "ingredients": {
            "dry": [FLOUR, ing("Toppings", 1, "to taste"), ing("Unobtainium flakes", 1, "cup")]
        },
    },
    "mystery-stew": {
        "servings": 2,
        "ingredients": {"dry": [ing("Unobtainium flakes", 2, "cup"), ing("Salt", 1, "handful")]},
    },
    "no-yield": {"ingredients": {"dry": [FLOUR]}},
    "doughnuts": {
        "servings": 6,
        "ingredients": {"dry": [FLOUR], "wet": [ing("Vegetable oil", 4, "cups", "for frying")]},
    },
}


def test_report_counts_recipes_and_gives_every_skip_reason():
    text = report.build_report(RECIPES.items(), "fixtures")

    assert "# Recipe nutrition coverage: fixtures" in text
    assert "- Recipes read: 5" in text
    assert "- Would show nutrition: 2 (40%)" in text
    assert "- Skipped: 3" in text
    assert "| flatbread | 4 | 114 |" in text
    shown, skipped = text.split("## Skipped recipes and every reason")
    assert "loaded-nachos" not in shown.split("## Recipes that would show nutrition")[1]
    assert skipped.count("- **") == 3
    for expected in [
        "- **loaded-nachos**\n  - Toppings: ",
        "  - Unobtainium flakes: ",
        "- **mystery-stew**\n  - Unobtainium flakes: ",
        "  - Salt (handful): ",
        "- **no-yield**\n  - ",
    ]:
        assert expected in skipped, expected
    # Two recipes are blocked by the same unmapped ingredient; each reason counts once a recipe.
    assert "| unobtainium flakes | 2 |" in text
    assert "| toppings | 1 |" in text
    reasons = text.split("## Why recipes are skipped")[1].split("## Ingredients not in the map")[0]
    counts = dict(
        (cells[1].strip(), int(cells[2]))
        for cells in (row.split("|") for row in reasons.splitlines() if row.startswith("| "))
        if cells[2].strip().isdigit()
    )
    assert sorted(counts.values(), reverse=True) == [2, 1, 1]
    assert sum(counts.values()) == 4


def test_report_states_the_reason_in_words():
    text = report.build_report(RECIPES.items(), "fixtures")

    assert "  - Unobtainium flakes: ingredient not in the ingredient map" in text
    assert "  - Salt (handful): unit not in the unit table" in text
    assert "  - Toppings: ingredient not in the ingredient map" in text
    assert "| doughnuts | 6 |" in text
    assert "  - servings is None: no positive whole serving count" in text


def test_report_on_no_recipes_is_still_a_report():
    text = report.build_report([], "nothing")

    assert "- Recipes read: 0" in text and "- Would show nutrition: 0 (n/a)" in text


def test_report_dir_mode_reads_saved_recipes(tmp_path, capsys):
    for slug, data in RECIPES.items():
        (tmp_path / f"{slug}.json").write_text(json.dumps(data), encoding="utf-8")

    assert report.main(["dir", str(tmp_path)]) == 0

    out = capsys.readouterr().out
    assert f"# Recipe nutrition coverage: {tmp_path}" in out
    assert "- Recipes read: 5" in out and "- Skipped: 3" in out


def test_report_site_mode_reads_the_sitemap_and_the_public_recipe_api(monkeypatch, capsys):
    pages = {
        "https://example.test/sitemap.xml": (
            "<urlset><url><loc>https://example.test/</loc></url>"
            "<url><loc>https://example.test/r/flatbread</loc></url>"
            "<url><loc>https://example.test/r/mystery-stew</loc></url></urlset>"
        ),
        "https://example.test/api/recipes/public/flatbread": json.dumps(RECIPES["flatbread"]),
        "https://example.test/api/recipes/public/mystery-stew": json.dumps(RECIPES["mystery-stew"]),
    }
    monkeypatch.setattr(report, "_get", pages.__getitem__)

    assert report.main(["site", "https://example.test/"]) == 0

    out = capsys.readouterr().out
    assert "- Recipes read: 2" in out and "- Would show nutrition: 1 (50%)" in out
    assert "- **mystery-stew**" in out


@pytest.fixture
def app():
    app = create_app(
        TESTING=True,
        RECIPE_NUTRITION_ENABLED=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        WTF_CSRF_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _add(slug, data, public=True):
    db.session.add(Recipe(id=str(uuid.uuid4()), name=slug, slug=slug, is_public=public, data=data))
    db.session.commit()


def test_disabled_nutrition_refuses_writes_even_before_the_first_recipe(app):
    app.config["RECIPE_NUTRITION_ENABLED"] = False
    with pytest.raises(SystemExit, match="RECIPE_NUTRITION_ENABLED"):
        report.recipes_from_db(True, app)

    _add("flatbread", RECIPES["flatbread"])
    with pytest.raises(SystemExit, match="RECIPE_NUTRITION_ENABLED"):
        report.recipes_from_db(True, app)
    assert RecipeNutrition.query.count() == 0
    assert "- Would show nutrition: 1 (100%)" in report.build_report(
        report.recipes_from_db(False, app), "db"
    )


def test_report_db_mode_reads_public_recipes_and_stores_only_with_write(app):
    _add("flatbread", RECIPES["flatbread"])
    _add("mystery-stew", RECIPES["mystery-stew"])
    _add("private-draft", RECIPES["flatbread"], public=False)

    pairs = report.recipes_from_db(False, app)

    assert [slug for slug, _ in pairs] == ["flatbread", "mystery-stew"]
    assert RecipeNutrition.query.count() == 0
    assert "- Would show nutrition: 1 (50%)" in report.build_report(pairs, "db")

    report.recipes_from_db(True, app)

    slugs = {recipe.id: recipe.slug for recipe in Recipe.query.all()}
    rows = {slugs[row.recipe_id]: row for row in RecipeNutrition.query.all()}
    assert set(rows) == {"flatbread", "mystery-stew"}
    assert rows["flatbread"].status == "ok" and rows["flatbread"].source
    assert rows["flatbread"].computed_at is not None
    assert rows["mystery-stew"].status == "skipped"
    assert {reason["code"] for reason in rows["mystery-stew"].detail["reasons"]} == {
        "ingredient_unmatched",
        "unit_unknown",
    }
