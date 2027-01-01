"""Stored nutrition, the recipe page's panel and the Recipe JSON-LD (KAN-424).

The arithmetic is covered in test_nutrition_calculator.py. These tests cover
what is kept and what a reader and a crawler are shown: every figure has a
stored source and date, a recipe that cannot be computed shows nothing and has
a stored reason, and a failure anywhere here still renders the page.
"""

import dataclasses
import html
import json
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.recipe_nutrition import RecipeNutrition  # noqa: E402
from models.user import User  # noqa: E402
from repositories import db_recipe_repository  # noqa: E402
from scripts.recipe_nutrition_report import recipes_from_db  # noqa: E402
from services import recipe_nutrition  # noqa: E402
from services.nutrition.tables import load_tables  # noqa: E402
from services.public_seo import _recipe_json_ld  # noqa: E402
from services.recipe_nutrition import (  # noqa: E402
    BRAND_NOTE,
    current_nutrition,
    inputs_hash,
    nutrition_for_page,
    nutrition_inputs,
    store_nutrition,
)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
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


@pytest.fixture
def client(app):
    return app.test_client()


def ing(name, amount, units, notes=None):
    line = {"name": name, "amount": amount, "units": units}
    if notes:
        line["notes"] = notes
    return line


# The hand-computed fixture A of test_nutrition_calculator.py: 180.055 kcal,
# 12.95595 g fat, 3.25049 g saturated, 5.1141 g carbohydrate, 2.6075 g fiber,
# 8.4749 g protein and 751.325 mg sodium per serving, and no sugars figure
# because the Bragg record has none.
CHEESE_SAUCE = {
    "wet": [ing("Vegan butter", 2, "Tbsp"), ing("Unsweetened soy milk", 1, "cup")],
    "dry": [ing("Nutritional yeast", 0.25, "cup"), ing("Salt", 0.5, "tsp")],
}


def add_recipe(slug="cheese-sauce", ingredients=None, servings=2, public=True, **extra):
    data = {
        "name": "Cheese Sauce",
        "description": "A quick sauce.",
        "ingredients": CHEESE_SAUCE if ingredients is None else ingredients,
        "instructions": [{"step": 1, "description": "Whisk over a low heat."}],
        **extra,
    }
    if servings is not None:
        data["servings"] = servings
    recipe = Recipe(
        id=str(uuid.uuid4()), name="Cheese Sauce", slug=slug, is_public=public, data=data
    )
    db.session.add(recipe)
    db.session.commit()
    return recipe


def recipe_json_ld(body):
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, flags=re.S)
    return next(block for block in map(json.loads, blocks) if block.get("@type") == "Recipe")


def panel(body):
    start = body.find('<section id="nutrition"')
    if start == -1:
        return None
    return html.unescape(" ".join(body[start : body.index("</section>", start)].split()))


# ── What is stored ───────────────────────────────────────────────────────────


def test_stored_nutrition_keeps_figures_source_and_date(app):
    recipe = add_recipe()
    before = datetime.utcnow()

    row = store_nutrition(recipe)

    assert row.status == "ok" and row.servings == 2
    assert row.per_serving["kcal"] == pytest.approx(180.055, rel=0.01)
    assert row.per_serving["sodium_mg"] == pytest.approx(751.325, rel=0.01)
    assert before <= row.computed_at <= datetime.utcnow()
    assert row.source == [
        "FoodData Central Branded record 2486564, published 2023-02-16",
        "FoodData Central Branded record 2779028, published 2026-10-22",
        "USDA FoodData Central, SR Legacy 2018-04",
    ]
    by_name = {line["name"]: line for line in row.detail["lines"]}
    assert by_name["Nutritional yeast"]["fdc_id"] == "2486564"
    assert by_name["Nutritional yeast"]["grams"] == pytest.approx(20)
    assert by_name["Vegan butter"]["fdc_id"] == "2779028"
    assert by_name["Unsweetened soy milk"]["fdc_id"] == "175215"
    assert RecipeNutrition.query.count() == 1


def test_stored_nutrition_for_a_skipped_recipe_keeps_every_reason(app):
    recipe = add_recipe(
        ingredients={"dry": [ing("Unobtainium flakes", 1, "cup"), ing("Toppings", 1, "to taste")]}
    )

    row = store_nutrition(recipe)

    assert row.status == "skipped"
    assert row.per_serving is None and row.source is None
    assert [(r["code"], r["ingredient"]) for r in row.detail["reasons"]] == [
        ("ingredient_unmatched", "Unobtainium flakes"),
        ("ingredient_unmatched", "Toppings"),
    ]
    assert nutrition_for_page(recipe) is None


def test_stored_nutrition_is_reused_until_the_recipe_changes(app, monkeypatch):
    recipe = add_recipe()
    first = current_nutrition(recipe)
    stamp, digest = first.computed_at, first.inputs_hash
    calls = []
    real = recipe_nutrition.compute
    monkeypatch.setattr(recipe_nutrition, "compute", lambda inputs: calls.append(1) or real(inputs))

    assert current_nutrition(recipe).computed_at == stamp
    recipe.data = {**recipe.data, "description": "Reworded, same food."}
    db.session.commit()
    assert current_nutrition(recipe).inputs_hash == digest
    assert calls == []

    recipe.data = {**recipe.data, "servings": 4}
    db.session.commit()
    halved = current_nutrition(recipe)
    assert calls == [1]
    assert halved.inputs_hash != digest and halved.servings == 4
    assert halved.per_serving["kcal"] == pytest.approx(90.0275, rel=0.01)

    recipe.data = {
        **recipe.data,
        "ingredients": {"dry": [ing("Unobtainium flakes", 1, "cup")]},
    }
    db.session.commit()
    assert current_nutrition(recipe).status == "skipped"
    assert RecipeNutrition.query.count() == 1


def test_stored_nutrition_is_recomputed_when_the_tables_or_the_engine_change(app, monkeypatch):
    recipe = add_recipe()
    digest = current_nutrition(recipe).inputs_hash

    with monkeypatch.context() as patch:
        patch.setattr(recipe_nutrition, "ENGINE_VERSION", recipe_nutrition.ENGINE_VERSION + 1)
        engine_digest = current_nutrition(recipe).inputs_hash
    assert engine_digest != digest

    other_tables = dataclasses.replace(load_tables(), version="another-version")
    with monkeypatch.context() as patch:
        patch.setattr(recipe_nutrition, "load_tables", lambda: other_tables)
        tables_digest = current_nutrition(recipe).inputs_hash
    assert tables_digest not in (digest, engine_digest)

    assert inputs_hash(nutrition_inputs(recipe)) == digest
    assert current_nutrition(recipe).inputs_hash == digest
    assert RecipeNutrition.query.count() == 1


def test_stored_nutrition_survives_another_request_storing_first(app, monkeypatch):
    """Two first reads at once: the loser of the unique row writes over the winner's."""
    recipe = add_recipe()
    recipe_id = recipe.id
    real = recipe_nutrition._stored
    seen = []

    def stale_read(session, wanted):
        if not seen:
            seen.append(1)
            session.execute(
                RecipeNutrition.__table__.insert().values(
                    recipe_id=wanted,
                    inputs_hash="theirs",
                    status="skipped",
                    computed_at=datetime.utcnow(),
                )
            )
            session.commit()
            return None
        return real(session, wanted)

    monkeypatch.setattr(recipe_nutrition, "_stored", stale_read)

    row = store_nutrition(recipe)

    assert row.status == "ok" and row.inputs_hash != "theirs"
    assert RecipeNutrition.query.filter_by(recipe_id=recipe_id).count() == 1


@pytest.fixture
def file_app(monkeypatch, tmp_path):
    """An app on a database file, so a second session is a second connection."""
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    app = create_app(
        TESTING=True,
        RECIPE_NUTRITION_ENABLED=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'nutrition.db'}",
        WTF_CSRF_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def test_slow_request_never_writes_over_the_result_for_a_newer_recipe(file_app, monkeypatch):
    """A request still working on the old recipe when an edit and its result land.

    The first request loaded the recipe at two servings. While it computes,
    another session saves the recipe at four servings and stores that result.
    The first request must not put its two-serving figures back.
    """
    recipe = add_recipe(servings=2)
    recipe_id = recipe.id
    old_hash = inputs_hash(nutrition_inputs(recipe))
    edited = {**recipe.data, "servings": 4}
    new_hash = inputs_hash({"servings": 4, "ingredients": edited["ingredients"]})
    real = recipe_nutrition.compute
    computed = []

    def slow_compute(inputs):
        result = real(inputs)
        computed.append(inputs["servings"])
        if len(computed) == 1:
            with Session(db.engine) as other:
                other.get(Recipe, recipe_id).data = edited
                other.add(
                    RecipeNutrition(
                        recipe_id=recipe_id,
                        inputs_hash=new_hash,
                        status="ok",
                        servings=4,
                        per_serving={"kcal": 90.0275},
                        computed_at=datetime.utcnow(),
                    )
                )
                other.commit()
        return result

    monkeypatch.setattr(recipe_nutrition, "compute", slow_compute)
    assert recipe.data["servings"] == 2  # the first request's copy, loaded before the edit

    response = file_app.test_client().get("/r/cheese-sauce")
    body = response.get_data(as_text=True)

    assert computed == [2, 4]
    assert response.status_code == 200
    assert str(recipe_json_ld(body)["recipeYield"]).startswith("2")
    assert panel(body) is None and "nutrition" not in recipe_json_ld(body)
    with Session(db.engine) as check:
        rows = check.query(RecipeNutrition).filter_by(recipe_id=recipe_id).all()
        assert [(row.inputs_hash, row.servings) for row in rows] == [(new_hash, 4)]
        assert rows[0].inputs_hash != old_hash
        assert rows[0].per_serving["kcal"] == pytest.approx(180.055 / 2, rel=0.01)


@pytest.mark.parametrize("bulk", [False, True], ids=["public-route", "bulk-fill"])
def test_nutrition_never_uses_a_recipe_withdrawn_while_computing(file_app, monkeypatch, bulk):
    recipe = add_recipe()
    recipe_id = recipe.id
    real = recipe_nutrition.compute

    def unpublish_during_compute(inputs):
        with Session(db.engine) as other:
            withdrawn = other.get(Recipe, recipe_id)
            withdrawn.is_public = False
            withdrawn.name = "Private draft title"
            withdrawn.data = {
                **withdrawn.data,
                "name": withdrawn.name,
                "servings": 9,
                "instructions": [{"step": 1, "description": "Private draft instructions"}],
            }
            other.commit()
        return real(inputs)

    monkeypatch.setattr(recipe_nutrition, "compute", unpublish_during_compute)
    if bulk:
        assert recipes_from_db(True, file_app) == []
    else:
        client = file_app.test_client()
        response = client.get("/r/cheese-sauce")
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Private draft" not in body
        assert recipe_json_ld(body)["name"] == "Cheese Sauce"
        assert panel(body) is None and "nutrition" not in recipe_json_ld(body)
        assert client.get("/r/cheese-sauce").status_code == 404
    assert RecipeNutrition.query.count() == 0


@pytest.mark.parametrize("fail", [False, True])
def test_publishing_a_draft_attempts_nutrition_without_a_page_read(app, monkeypatch, fail):
    owner = User(email="cook@example.com", name="Cook")
    db.session.add(owner)
    db.session.commit()
    draft = Recipe(
        id=str(uuid.uuid4()),
        name="Cheese Sauce",
        data={"name": "Cheese Sauce", "ingredients": CHEESE_SAUCE, "servings": 2},
        user_id=owner.id,
        is_public=False,
        origin="generated",
        status="ready",
    )
    db.session.add(draft)
    db.session.commit()
    assert RecipeNutrition.query.count() == 0
    calls = []
    real = recipe_nutrition.compute

    def compute(inputs):
        calls.append(inputs)
        if fail:
            raise RuntimeError("nutrition is down")
        return real(inputs)

    monkeypatch.setattr(recipe_nutrition, "compute", compute)
    published = db_recipe_repository.update_recipe(
        draft.id, {**draft.data, "is_public": True}, user_id=owner.id
    )

    assert published.is_public and len(calls) == 1
    if fail:
        assert RecipeNutrition.query.count() == 0
    else:
        row = RecipeNutrition.query.filter_by(recipe_id=published.id).one()
        assert row.status == "ok" and row.servings == 2


def test_recipe_that_keeps_changing_stores_nothing_rather_than_a_stale_result(app, monkeypatch):
    recipe = add_recipe()
    recipe_id = recipe.id
    real = recipe_nutrition.compute
    servings = iter(range(3, 100))

    def edit_while_computing(inputs):
        result = real(inputs)
        db.session.execute(
            Recipe.__table__.update()
            .where(Recipe.id == recipe_id)
            .values(data={**inputs, "servings": next(servings)})
        )
        db.session.commit()
        return result

    monkeypatch.setattr(recipe_nutrition, "compute", edit_while_computing)

    with pytest.raises(RuntimeError, match="could not store"):
        store_nutrition(recipe)
    db.session.rollback()
    assert RecipeNutrition.query.count() == 0


def test_nutrition_for_a_recipe_that_is_gone_stores_nothing(app):
    ghost = Recipe(id=str(uuid.uuid4()), name="Gone", slug="gone", is_public=True, data={})
    ghost.data = {"servings": 2, "ingredients": CHEESE_SAUCE}

    assert nutrition_for_page(ghost) is None
    assert RecipeNutrition.query.count() == 0


def test_stored_nutrition_goes_when_the_recipe_is_deleted(app):
    recipe = add_recipe()
    store_nutrition(recipe)

    db.session.delete(recipe)
    db.session.commit()

    assert RecipeNutrition.query.count() == 0


# ── The page and its JSON-LD ─────────────────────────────────────────────────


def test_recipe_page_shows_the_panel_and_emits_recipe_nutrition(app, client):
    add_recipe()

    body = client.get("/r/cheese-sauce").get_data(as_text=True)

    nutrition = recipe_json_ld(body)["nutrition"]
    # Label rounding of 180.055 kcal, 12.956 g fat, 3.250 g saturated, 5.114 g carbohydrate,
    # 2.608 g fiber, 8.475 g protein and 751.3 mg sodium.
    assert nutrition == {
        "@type": "NutritionInformation",
        "calories": "180 calories",
        "fatContent": "13 g",
        "saturatedFatContent": "3.5 g",
        "carbohydrateContent": "5 g",
        "fiberContent": "3 g",
        "proteinContent": "8 g",
        "sodiumContent": "750 mg",
    }
    assert recipe_json_ld(body)["recipeYield"] == "2"
    shown = panel(body)
    assert "Nutrition per serving" in shown
    for label, amount in [
        ("Calories", "180"),
        ("Fat", "13 g"),
        ("Saturated fat", "3.5 g"),
        ("Carbohydrate", "5 g"),
        ("Fiber", "3 g"),
        ("Protein", "8 g"),
        ("Sodium", "750 mg"),
    ]:
        assert f"<li><span>{label}</span> <strong>{amount}</strong></li>" in shown
    # The stored row keeps the figure the label rounds from.
    assert RecipeNutrition.query.one().per_serving["sodium_mg"] == pytest.approx(751.325, rel=0.01)
    assert "Sugars" not in shown
    today = datetime.utcnow().date().isoformat()
    assert f"Computed on {today} from the ingredients as listed, divided by 2 servings." in shown
    assert (
        "Source: FoodData Central Branded record 2486564, published 2023-02-16; "
        "FoodData Central Branded record 2779028, published 2026-10-22; "
        "USDA FoodData Central, SR Legacy 2018-04." in shown
    )
    assert "calculated figures, not a laboratory analysis" in shown
    # The page is what stored the result.
    stored = RecipeNutrition.query.one()
    assert stored.status == "ok" and stored.computed_at.date().isoformat() == today


def test_recipe_page_names_brands_as_sources_only(app, client):
    add_recipe()

    shown = panel(client.get("/r/cheese-sauce").get_data(as_text=True))

    assert "Figures from a product label:" in shown
    assert "Vegan butter: Earth Balance Original Buttery Spread" in shown
    assert "Nutritional yeast: Bragg Nutritional Yeast" in shown
    assert BRAND_NOTE in shown
    assert BRAND_NOTE == (
        "Brands are named only as the source of the nutrition figures. "
        "They are not endorsed or required."
    )


def test_recipe_page_says_what_a_stand_in_and_a_vague_amount_counted_as(app, client):
    add_recipe(
        servings=4,
        ingredients={
            "dry": [
                ing("All-purpose flour", 2, "cups"),
                ing("Salt", 1, "to taste"),
                ing("Black pepper", 1, "pinch"),
            ],
            "wet": [ing("Unsweetened plant milk", 1, "cup"), ing("Olive oil spray", 2, "spray")],
        },
    )

    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    text = html.unescape(" ".join(body.split()))

    assert (
        '<small class="public-ingredient-counted">* counted as 1/2 tsp (1/8 tsp per serving) '
        "for the nutrition figures</small>" in text
    )
    assert (
        '<small class="public-ingredient-counted">* counted as 1/2 tsp '
        "for the nutrition figures</small>" in text
    )
    assert (
        '<small class="public-ingredient-counted">* not counted in the nutrition figures</small>'
        in text
    )
    assert text.count("public-ingredient-counted") == 3
    shown = panel(body)
    assert "Unsweetened plant milk is counted as unsweetened soy milk." in shown
    assert (
        "* A starred ingredient says how its amount was handled in the nutrition figures." in shown
    )
    assert "Figures from a product label" not in shown and BRAND_NOTE not in shown


def test_recipe_page_with_exact_amounts_and_no_brand_has_no_notes(app, client):
    add_recipe(ingredients={"dry": [ing("All-purpose flour", 2, "cups"), ing("Salt", 1, "tsp")]})

    body = client.get("/r/cheese-sauce").get_data(as_text=True)

    assert "public-nutrition-notes" not in panel(body)
    assert "public-ingredient-counted" not in body
    assert "Sugars" in panel(body) and "sugarContent" in recipe_json_ld(body)["nutrition"]


def test_recipe_page_discloses_cooking_assumptions_and_sources(app, client):
    add_recipe(
        servings=4,
        ingredients={
            "wet": [
                ing("Aquafaba", 1, "cup"),
                ing("Vegetable oil", 4, "cups", "for frying"),
                ing("Vegetable broth", 1, "cup", "for simmering"),
                ing("Low-sodium vegetable broth", 1, "cup"),
            ]
        },
    )
    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    assert "assumed 10% of the listed frying oil was absorbed" in body
    assert "assumed none of the boiling or simmering liquid was consumed" in body
    shown = panel(body)
    assert "Pacific Foods Organic Low Sodium Vegetable Broth" in shown
    assert "CalorieKing, Aquafaba" in shown
    assert BRAND_NOTE in shown
    assert "calories" in recipe_json_ld(body)["nutrition"]


@pytest.mark.parametrize(
    "ingredients",
    [
        {"dry": [ing("Unobtainium flakes", 1, "cup")]},
        {"dry": [ing("All-purpose flour", 1, "cup"), ing("Toppings", 1, "to taste")]},
        {"dry": [ing("All-purpose flour", 1, "cup"), ing("Vegan Swiss cheese", 1, "cup")]},
        {
            "wet": [ing("Vegetable broth", 4, "cups", "for poaching")],
            "dry": [ing("Salt", 1, "tsp")],
        },
        {"dry": [ing("All-purpose flour", 1, "handful")]},
    ],
)
def test_recipe_page_emits_nothing_when_any_ingredient_fails(app, client, ingredients):
    add_recipe(ingredients=ingredients)

    response = client.get("/r/cheese-sauce")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "nutrition" not in recipe_json_ld(body)
    assert panel(body) is None
    assert "Nutrition per serving" not in body and "public-ingredient-counted" not in body
    stored = RecipeNutrition.query.one()
    assert stored.status == "skipped" and stored.detail["reasons"]


@pytest.mark.parametrize("servings", [None, 0, "", "a few", -2])
def test_recipe_page_emits_nothing_without_a_serving_count(app, client, servings):
    add_recipe(servings=servings)

    body = client.get("/r/cheese-sauce").get_data(as_text=True)

    assert "nutrition" not in recipe_json_ld(body)
    assert panel(body) is None
    assert [reason["code"] for reason in RecipeNutrition.query.one().detail["reasons"]] == [
        "yield_missing"
    ]


def test_recipe_json_ld_never_carries_nutrition_without_a_yield(app):
    recipe = add_recipe()
    facts = nutrition_for_page(recipe)
    assert facts and facts["json_ld"]["calories"] == "180 calories"

    def build(target):
        return _recipe_json_ld(target, "https://example.test/r/cheese-sauce", None, nutrition=facts)

    with app.test_request_context("/r/cheese-sauce"):
        assert build(recipe)["nutrition"]["calories"] == "180 calories"
        recipe.data = {key: value for key, value in recipe.data.items() if key != "servings"}
        without_yield = build(recipe)
    assert "recipeYield" not in without_yield and "nutrition" not in without_yield


def test_recipe_page_second_read_uses_the_stored_result(app, client, monkeypatch):
    add_recipe()
    first = client.get("/r/cheese-sauce").get_data(as_text=True)
    stamp = RecipeNutrition.query.one().computed_at
    monkeypatch.setattr(
        recipe_nutrition, "compute", lambda inputs: pytest.fail("computed a second time")
    )

    second = client.get("/r/cheese-sauce").get_data(as_text=True)

    assert recipe_json_ld(second)["nutrition"] == recipe_json_ld(first)["nutrition"]
    assert RecipeNutrition.query.one().computed_at == stamp


@pytest.mark.parametrize(
    "broken",
    ["compute", "_stored", "load_tables"],
)
def test_recipe_page_still_renders_when_nutrition_fails(app, client, monkeypatch, broken):
    add_recipe()

    def boom(*_args, **_kwargs):
        raise RuntimeError("nutrition is down")

    monkeypatch.setattr(recipe_nutrition, broken, boom)

    response = client.get("/r/cheese-sauce")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Cheese Sauce" in body and "Whisk over a low heat." in body
    assert "nutrition" not in recipe_json_ld(body) and panel(body) is None


def test_recipe_page_still_renders_when_the_nutrition_table_is_missing(app, client):
    add_recipe()
    db.session.execute(db.text("DROP TABLE recipe_nutrition"))
    db.session.commit()

    response = client.get("/r/cheese-sauce")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Cheese Sauce" in body
    assert "nutrition" not in recipe_json_ld(body) and panel(body) is None


def test_private_recipe_page_stores_no_nutrition(app, client):
    add_recipe(public=False)

    assert client.get("/r/cheese-sauce").status_code == 404
    assert RecipeNutrition.query.count() == 0


def test_stored_row_without_calories_is_not_shown(app):
    recipe = add_recipe()
    store_nutrition(recipe)
    row = RecipeNutrition.query.filter_by(recipe_id=recipe.id).one()
    row.per_serving = {"protein_g": 1.0}
    db.session.commit()

    assert nutrition_for_page(recipe) is None


def test_dietary_context_refreshes_the_stored_choice_on_publish_and_on_read(app, client):
    recipe = add_recipe(ingredients={"sauce": [ing("Soy sauce or tamari", 2, "Tbsp")]})
    first = store_nutrition(recipe)
    assert first.detail["lines"][0]["fdc_id"] == "172473"
    recipe.data = {**recipe.data, "tags": ["quick", "gluten-free"]}
    db.session.commit()
    recipe_nutrition.refresh_published_nutrition(recipe.id)
    stored = RecipeNutrition.query.one()
    assert stored.detail["lines"][0]["fdc_id"] == "2545334"
    assert stored.inputs_hash != first.inputs_hash
    saved = stored.inputs_hash
    recipe.data = {**recipe.data, "tags": ["GF", "supper"], "description": "Same ingredients."}
    db.session.commit()
    assert inputs_hash(nutrition_inputs(recipe)) == saved
    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    assert "San-J Reduced Sodium Gluten Free Tamari" in panel(body)
    assert "contains wheat" not in panel(body)
    facts = recipe_json_ld(body)["nutrition"]
    assert facts["sodiumContent"] == "710 mg"
    assert "sugarContent" not in facts and "fiberContent" not in facts
    recipe.data = {**recipe.data, "tags": []}
    db.session.commit()
    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    assert "low-sodium soy sauce (shoyu, contains wheat)" in panel(body)
    assert recipe_json_ld(body)["nutrition"]["sodiumContent"] == "510 mg"
    recipe.name = "Wheat-free tacos"
    db.session.commit()
    assert current_nutrition(recipe).inputs_hash == saved
    assert RecipeNutrition.query.count() == 1


def test_calculation_table_pairs_grouped_original_lines_with_counted_measures(app, client):
    add_recipe(
        ingredients={
            "first": [
                ing("Vegan mayonnaise", 0.25, "cup"),
                ing("White rice", 1, "cup", "rinsed"),
                ing("Black pepper", 1, "pinch"),
            ],
            "second <b>group</b>": [
                ing("Vegan mayonnaise", 1, "Tbsp", "oil based"),
                ing("Carrots", 10, "g", "fresh <script>alert(1)</script>"),
                ing("Low-sodium vegetable broth", 1, "cup"),
            ],
        },
    )
    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    shown = panel(body)
    assert "For nutrition only" in shown
    assert "<details" in shown and "<summary" in shown and "<table" in shown
    assert '<th scope="col">In the recipe</th>' in shown
    assert '<th scope="col">Used for nutrition</th>' in shown
    assert "Amounts for the whole recipe" in shown
    assert "White rice is counted as long-grain white rice, dry." in shown
    assert "Vegan mayonnaise is counted as" not in shown
    assert "<script>alert(1)</script>" not in body and "second <b>group</b>" not in body
    assert "second &lt;b&gt;group&lt;/b&gt;" in body
    cells = re.findall(r'<tr>\s*<th scope="row">(.+?)</th>\s*<td>(.+?)</td>\s*</tr>', shown)
    assert len(cells) == 6
    assert [original for original, _ in cells] == recipe_json_ld(body)["recipeIngredient"]
    assert [original for original, _ in cells if "mayonnaise" in original] == [
        "0.25 cup Vegan mayonnaise",
        "1 Tbsp Vegan mayonnaise (oil based)",
    ]
    assert "tofu-based mayonnaise" in cells[0][1] and "60 g" in cells[0][1]
    assert "long-grain white rice, dry" in cells[1][1] and "185 g" in cells[1][1]
    assert "Not counted" in cells[2][1]
    assert "oil-based mayonnaise dressing" in cells[3][1] and "15 g" in cells[3][1]
    assert "240 ml" in cells[5][1] and "Pacific Foods" in cells[5][1]


def test_conflicting_preparation_removes_stale_disclosure_and_json_ld(app, client):
    recipe = add_recipe(ingredients={"main": [ing("White rice", 1, "cup", "rinsed")]})
    store_nutrition(recipe)
    recipe.data = {
        **recipe.data,
        "ingredients": {
            "main": [ing("White rice", 1, "cup", "dry, not rinsed or partially cooked")]
        },
    }
    db.session.commit()
    body = client.get("/r/cheese-sauce").get_data(as_text=True)
    assert panel(body) is None and "nutrition" not in recipe_json_ld(body)
    assert "dry, not rinsed or partially cooked" in body
    assert RecipeNutrition.query.one().status == "skipped"
