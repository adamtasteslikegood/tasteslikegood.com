"""Release isolation for nutrition on public recipes (KAN-424)."""

import json
import re
import sys
from pathlib import Path

import pytest
from sqlalchemy import event

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app
from extensions import db
from models.recipe_nutrition import RecipeNutrition
from models.user import User
from repositories import db_recipe_repository as recipes
from services import recipe_nutrition as nutrition
from services.recipe_metadata import build_metadata


@pytest.fixture
def app(monkeypatch, request):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("FLASK_SECRET_KEY", "local-test-only")
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    setting = getattr(request, "param", None)
    if setting is None:
        monkeypatch.delenv("RECIPE_NUTRITION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("RECIPE_NUTRITION_ENABLED", setting)
    monkeypatch.delitem(sys.modules, "config")
    app = create_app(
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        MARKDOWN_FOR_AGENTS=True,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def draft(app, mark_generated):
    owner = User(email="publisher@example.test", name="Cook")
    db.session.add(owner)
    db.session.commit()
    recipe = recipes.create_recipe(
        {
            "name": "Flatbread",
            "servings": 4,
            "tags": ["Italian"],
            "ingredients": {
                "dry": [
                    {"name": "All-purpose flour", "amount": 2, "units": "cups"},
                    {"name": "Salt", "amount": 1, "units": "to taste"},
                ]
            },
        },
        user_id=owner.id,
    )
    mark_generated(recipe.id)
    return recipe


@pytest.mark.parametrize(
    "app, enabled",
    [(None, False), ("false", False), ("typo", False), ("true", True)],
    indirect=["app"],
)
def test_nutrition_never_controls_publication_or_cuisine(app, draft, no_metadata_queue, enabled):
    recipe = recipes.update_recipe(draft.id, {"is_public": True}, user_id=draft.user_id)
    assert recipe.is_public and recipe.slug
    assert no_metadata_queue == [("recipe-metadata", {"recipe_id": recipe.id})]
    assert RecipeNutrition.query.count() == int(enabled)
    assert build_metadata(recipe, use_model=False).cuisine == "Italian"

    client = app.test_client()
    path = f"/r/{recipe.slug}"
    html = client.get(path).get_data(as_text=True)
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, flags=re.S)
    data = next(block for block in map(json.loads, blocks) if block.get("@type") == "Recipe")
    assert data["recipeCuisine"] == ["Italian"]
    assert ('<section id="nutrition"' in html) is enabled
    assert ("nutrition" in data) is enabled
    assert ("public-ingredient-counted" in html) is enabled
    markdown = client.get(path, headers={"Accept": "text/markdown"})
    assert markdown.mimetype == "text/markdown"
    assert ("Nutrition per serving" in markdown.get_data(as_text=True)) is enabled

    private = recipes.update_recipe(recipe.id, {"is_public": False}, user_id=recipe.user_id)
    assert not private.is_public and client.get(path).status_code == 404


@pytest.mark.parametrize("state", ["missing", "current", "stale"])
def test_disabled_nutrition_never_uses_or_repairs_a_snapshot(app, draft, monkeypatch, state):
    app.config["RECIPE_NUTRITION_ENABLED"] = state != "missing"
    recipe = recipes.update_recipe(draft.id, {"is_public": True}, user_id=draft.user_id)
    if state != "missing":
        assert RecipeNutrition.query.one().status == "ok"
    if state == "stale":
        recipe.data = {**recipe.data, "servings": 8}
        db.session.commit()
    app.config["RECIPE_NUTRITION_ENABLED"] = False
    recipe_id, path = recipe.id, f"/r/{recipe.slug}"
    queries = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_args):
        queries.append(statement)

    monkeypatch.setattr(nutrition, "compute", lambda *_: pytest.fail("computed while disabled"))
    monkeypatch.setattr(nutrition, "load_tables", lambda: pytest.fail("loaded while disabled"))
    nutrition.refresh_published_nutrition(recipe_id)
    assert nutrition.current_nutrition(recipe) is None
    assert nutrition.store_nutrition(recipe) is None
    assert queries == []
    for accept in ("text/html", "text/markdown"):
        response = app.test_client().get(path, headers={"Accept": accept})
        body = response.get_data(as_text=True)
        assert response.status_code == 200 and response.mimetype == accept
        assert "Flatbread" in body and "nutrition" not in body.lower()
        assert "public-ingredient-counted" not in body
    assert not any("recipe_nutrition" in sql for sql in queries)

    db.session.delete(recipe)
    db.session.commit()
    assert RecipeNutrition.query.count() == 0
