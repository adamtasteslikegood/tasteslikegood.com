"""Tests for scripts/recipe_cuisine_report.py (KAN-423).

The report is the check that every published recipe has a decided cuisine: it
lists the undecided ones and exits 1 while any remain.
"""

import importlib.util
import re
import sys
import uuid
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.recipe_metadata import RecipeMetadata  # noqa: E402
from services.recipe_metadata import inputs_hash, metadata_inputs  # noqa: E402


def _load_report():
    path = Path(__file__).resolve().parent.parent / "scripts" / "recipe_cuisine_report.py"
    spec = importlib.util.spec_from_file_location("recipe_cuisine_report", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = _load_report()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    app = create_app(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        WTF_CSRF_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _recipe(slug, *, cuisine="unset", public=True, stale=False):
    """A recipe, with a metadata version carrying ``cuisine`` unless it is "unset"."""
    name = slug.replace("-", " ").title()
    recipe = Recipe(
        id=str(uuid.uuid4()),
        name=name,
        slug=slug,
        is_public=public,
        data={"name": name, "description": f"{name} description.", "tags": ["vegan"]},
    )
    db.session.add(recipe)
    db.session.commit()
    if cuisine != "unset":
        inputs = metadata_inputs(recipe)
        db.session.add(
            RecipeMetadata(
                recipe_id=recipe.id,
                version=1,
                seo_title=name,
                meta_description=inputs["description"],
                source="rule",
                inputs_hash="0" * 64 if stale else inputs_hash(inputs),
                inputs=inputs,
                cuisine=cuisine,
            )
        )
        db.session.commit()
    return recipe


def test_cuisine_report_db_buckets_public_recipes_and_exits_1_while_any_is_undecided(app, capsys):
    _recipe("pad-thai", cuisine="Thai")
    _recipe("banana-bread", cuisine="none")
    _recipe("mystery-stew", cuisine=None)
    _recipe("no-metadata-yet")
    # Decided for content the recipe has since moved on from: undecided today.
    _recipe("edited-since", cuisine="Italian", stale=True)
    _recipe("private-draft", public=False)

    assert report.report_db(app) == 1

    out = capsys.readouterr().out
    decided, rest = out.split("none      ")
    none, undecided = rest.split("undecided ")
    assert decided.splitlines()[0] == "decided   1"
    assert "pad-thai" in decided and "Thai" in decided
    assert none.splitlines()[0] == "1" and "banana-bread" in none
    assert undecided.splitlines()[0] == "3"
    assert [line.strip() for line in undecided.splitlines()[1:]] == [
        "edited-since",
        "mystery-stew",
        "no-metadata-yet",
    ]
    assert "private-draft" not in out


def test_cuisine_report_db_exits_0_when_every_public_recipe_is_decided(app, capsys):
    _recipe("pad-thai", cuisine="Thai")
    _recipe("banana-bread", cuisine="none")
    _recipe("private-draft", public=False)

    assert report.report_db(app) == 0
    assert "undecided 0" in capsys.readouterr().out


def _page(recipe_json_ld):
    import json

    return f'<script type="application/ld+json">{json.dumps(recipe_json_ld)}</script>'


def test_cuisine_report_site_lists_the_pages_without_recipe_cuisine(monkeypatch, capsys):
    base = "https://example.test"
    pages = {
        f"{base}/sitemap.xml": (
            f"<urlset><url><loc>{base}/browse</loc></url>"
            f"<url><loc>{base}/r/pad-thai</loc></url>"
            f"<url><loc>{base}/r/banana-bread</loc></url></urlset>"
        ),
        f"{base}/r/pad-thai": _page({"@type": "Recipe", "recipeCuisine": ["Thai"]}),
        f"{base}/r/banana-bread": _page({"@type": "Recipe", "name": "Banana Bread"}),
    }
    monkeypatch.setattr(report, "_get", lambda url: pages[url])

    assert report.report_site(f"{base}/") == 1

    out = capsys.readouterr().out
    assert "recipe pages        2" in out
    assert "without recipeCuisine 1" in out
    assert "banana-bread" in out and "pad-thai" not in out


def test_cuisine_report_site_exits_0_when_every_page_has_recipe_cuisine(monkeypatch):
    base = "https://example.test"
    pages = {
        f"{base}/sitemap.xml": f"<urlset><url><loc>{base}/r/pad-thai</loc></url></urlset>",
        f"{base}/r/pad-thai": _page({"@type": "Recipe", "recipeCuisine": ["Thai"]}),
    }
    monkeypatch.setattr(report, "_get", lambda url: pages[url])

    assert report.report_site(base) == 0


def test_cuisine_report_sql_trims_tags_with_the_whitespace_python_strips():
    # The production SQL rebuilds a recipe's inputs to find its current
    # version. A tag trimmed differently from metadata_inputs (str.strip)
    # would list a decided recipe as undecided.
    literals = re.findall(r"E'([^']*)'", report.__doc__)
    assert literals, "the docstring SQL no longer declares its whitespace set"
    chars = "".join(literals).encode("ascii").decode("unicode_escape")

    assert set(chars) == {chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace()}
    assert len(chars) == len(set(chars))
