"""Tests for the public SSR routes (TAS-2718).

Covers:
- /r/<slug> renders only published recipes, 404 for private / missing
- /r/<slug> emits SEO metadata + Recipe JSON-LD for public recipe pages
- /browse paginates and only lists is_public=True recipes
- /browse uses eager loading (joinedload) to avoid N+1 on Recipe.user
- /sitemap.xml lists only public routes
- /api/recipes/<id>/image is readable without ownership when is_public=True
"""

import base64
import json
import html
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from blueprints.public_bp import (  # noqa: E402
    DEFAULT_RECIPE_DESCRIPTION,
    SITE_SOCIAL_PROFILES,
    _format_ingredient,
    _pin_description,
    _pin_image_url,
    _safe_minutes,
    _step_name,
)
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.user import User  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    # _public_base_url() reads FRONTEND_URL per-request; a developer's .env
    # (e.g. http://localhost:8080) must not leak into the canonical-URL and
    # sitemap assertions. These tests pin the request-derived base.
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


@pytest.fixture
def client(app):
    return app.test_client()


def _without_related(body: str) -> str:
    """The page minus the "More vegan recipes" block (KAN-273).

    That block shows other public recipes' images under their own names, which
    is correct; the image-attribution tests are about the page's OWN media
    (hero, og:image, JSON-LD, Pinterest pin), so they assert on the rest.
    """
    start = body.find('<section class="public-related"')
    if start == -1:
        return body
    end = body.index("</section>", start) + len("</section>")
    return body[:start] + body[end:]


def _make_recipe(name, slug, *, public=True, owner=None, data=None):
    return Recipe(
        id=str(uuid.uuid4()),
        user_id=owner.id if owner else None,
        name=name,
        slug=slug,
        is_public=public,
        data=data or {"name": name, "description": f"{name} description"},
    )


def test_pin_image_url_rejects_a_missing_version_token():
    recipe = _make_recipe("No Image", "no-image")

    with pytest.raises(RuntimeError, match="without an image-version token"):
        _pin_image_url(recipe)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ([], "cup lentils"),
        ([1], "1 cup lentils"),
        ([1, 2], "1\u20132 cup lentils"),
    ],
)
def test_format_ingredient_handles_all_amount_array_lengths(amount, expected):
    assert _format_ingredient({"amount": amount, "units": "cup", "name": "lentils"}) == expected


@pytest.mark.parametrize("value", ["Infinity", "-Infinity", float("inf"), float("-inf")])
def test_safe_minutes_rejects_infinite_values(value):
    assert _safe_minutes(value) is None


def test_show_public_recipe_renders_html(app, client):
    with app.app_context():
        recipe = _make_recipe("Thai Peanut Noodles", "thai-peanut-noodles")
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/thai-peanut-noodles")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Thai Peanut Noodles" in body
    assert "Thai Peanut Noodles description" in body
    # KAN-362: static URLs carry the file's content hash.
    assert re.search(r'<script defer src="/static/js/public\.js\?v=[0-9a-f]{12}"></script>', body)
    assert "document.querySelectorAll('[data-open-kitchen]')" not in body
    # KAN-292: the shared same-origin consent gate is the only other script, and
    # the footer offers a way to reopen (and withdraw) the analytics choice.
    assert '<script defer src="/rum/consent.js"></script>' in body
    assert "data-analytics-settings" in body
    assert "datadoghq" not in body

    public_js = (Path(__file__).resolve().parent.parent / "static/js/public.js").read_text(
        encoding="utf-8"
    )
    # KAN-294 removed the Kitchen modal; only the save/toast behaviour remains.
    assert "[data-save-recipe]" in public_js
    assert 'getElementById("public-toast")' in public_js
    assert "spa-modal" not in public_js


def test_show_public_recipe_includes_seo_meta_and_json_ld(app, client):
    png_bytes = b"\x89PNG\r\n\x1a\nseo"
    with app.app_context():
        recipe = _make_recipe(
            "Thai Peanut Noodles",
            "thai-peanut-noodles",
            data={
                "name": "Thai Peanut Noodles",
                "description": "Creamy noodles with a spicy peanut sauce.",
                "prepTime": 15,
                "cookTime": 20,
                "servings": 4,
                "tags": ["vegan", "noodles"],
                "ingredients": {
                    "dry": [
                        {
                            "name": "Rice noodles",
                            "amount": 12,
                            "units": "oz",
                        }
                    ]
                },
                "instructions": [
                    {"step": 1, "description": "Boil the noodles."},
                    {"step": 2, "description": "Whisk the sauce."},
                ],
                "ai_image_data": base64.b64encode(png_bytes).decode("ascii"),
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    resp = client.get("/r/thai-peanut-noodles")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert '<link rel="canonical" href="http://localhost/r/thai-peanut-noodles">' in body
    assert '<meta property="og:title" content="Thai Peanut Noodles · Tasteslikegood.org">' in body
    # KAN-195: the rendered image URL carries a ?v=<marker> so a regenerated
    # photo is not hidden behind the endpoint's 24h Cache-Control.
    assert re.search(
        rf'<meta property="og:image" '
        rf'content="http://localhost/api/recipes/{re.escape(recipe_id)}/image\?v=[0-9a-f]+">',
        body,
    )
    assert '<meta name="twitter:card" content="summary_large_image">' in body
    assert 'type="application/ld+json"' in body
    assert '"@type": "Recipe"' in body
    assert '"prepTime": "PT15M"' in body
    assert '"cookTime": "PT20M"' in body
    assert '"totalTime": "PT35M"' in body
    assert "Save to your cookbook" in body
    assert "Save to Pinterest" in body


def test_pinterest_button_hidden_when_recipe_has_no_image(app, client):
    # A recipe with no fetchable image (no ai_image_gcs/ai_image_data/stock)
    # must not render a "Save to Pinterest" link — pinning it would create a
    # broken pin whose media 404s.
    with app.app_context():
        recipe = _make_recipe(
            "Imageless Stew",
            "imageless-stew",
            data={"name": "Imageless Stew", "description": "No picture yet."},
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/imageless-stew")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Save to Pinterest" not in body
    # The cookbook CTA is unconditional and must still be present.
    assert "Save to your cookbook" in body


def _pinterest_media_param(body: str) -> str:
    match = re.search(r'href="(https://www\.pinterest\.com/pin/create/button/\?[^"]+)"', body)
    assert match, "no Pinterest share link in page"
    href = html.unescape(match.group(1))
    return parse_qs(urlsplit(href).query)["media"][0]


@pytest.mark.parametrize(
    "image_field, expected_media",
    [
        (
            {"ai_image_data": base64.b64encode(b"\x89PNGpin").decode("ascii")},
            "endpoint",
        ),
        ({"ai_image_gcs": "gs://bucket/recipe/v1.png"}, "endpoint"),
        (
            {"stock_image_url": "https://img.example/stock.jpg"},
            "https://img.example/stock.jpg",
        ),
        (
            # Stored bytes win over whatever ai_image_url claims — the pin
            # media must be the URL the gate actually verified.
            {
                "ai_image_data": base64.b64encode(b"\x89PNGpin").decode("ascii"),
                "ai_image_url": "https://cdn.example/old.png",
            },
            "endpoint",
        ),
    ],
)
def test_pinterest_button_shown_when_recipe_has_image(app, client, image_field, expected_media):
    with app.app_context():
        recipe = _make_recipe(
            "Pinnable Pie",
            "pinnable-pie",
            data={"name": "Pinnable Pie", "description": "Has a photo.", **image_field},
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    resp = client.get("/r/pinnable-pie")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Save to Pinterest" in body
    media = _pinterest_media_param(body)
    if expected_media == "endpoint":
        # KAN-195: our own image endpoint is versioned; the stock-image case
        # below is someone else's host and must be passed through untouched.
        # KAN-284: the pin uses the 2:3 variant, versioned like the hero.
        # KAN-387: ``pv`` also changes when the pin transformation changes so
        # public HTTP caches do not keep serving the previous rendering.
        assert re.fullmatch(
            rf"http://localhost/api/recipes/{re.escape(recipe_id)}/image\?pin=1&v=[0-9a-f]+&pv=2",
            media,
        ), media
        assert f'data-pin-media="{html.escape(media)}"' in body
    else:
        assert media == expected_media


def test_pinterest_media_ignores_stale_ai_url_when_stock_exists(app, client):
    # Regression (Copilot review on #202): a stale ai_image_url with no
    # stored bytes next to a valid stock image passed the gate via the stock
    # URL but shipped the dead ai_image_url as the pin media. The media must
    # be the stock URL — the value that made the recipe pinnable.
    with app.app_context():
        recipe = _make_recipe(
            "Stale Link Curry",
            "stale-link-curry",
            data={
                "name": "Stale Link Curry",
                "description": "AI image bytes were never persisted.",
                "ai_image_url": "/api/recipes/00000000-dead-dead-dead-000000000000/image",
                "stock_image_url": "https://img.example/stock.jpg",
            },
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/stale-link-curry")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Save to Pinterest" in body
    assert _pinterest_media_param(body) == "https://img.example/stock.jpg"


def test_show_public_recipe_404_when_missing(client):
    resp = client.get("/r/does-not-exist")
    assert resp.status_code == 404


def test_show_public_recipe_404_when_private(app, client):
    with app.app_context():
        recipe = _make_recipe("Secret Sauce", "secret-sauce", public=False)
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/secret-sauce")
    assert resp.status_code == 404


def test_browse_lists_only_public_recipes(app, client):
    with app.app_context():
        db.session.add_all(
            [
                _make_recipe("Public One", "public-one"),
                _make_recipe("Public Two", "public-two"),
                _make_recipe("Private", "private", public=False),
            ]
        )
        db.session.commit()

    resp = client.get("/browse")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Public One" in body
    assert "Public Two" in body
    assert "Private" not in body
    assert '<link rel="canonical" href="http://localhost/browse">' in body


def test_browse_paginates(app, client):
    """Page size is 20; a page=2 request should render only the older rows."""
    with app.app_context():
        for idx in range(25):
            db.session.add(_make_recipe(f"Recipe {idx:02d}", f"recipe-{idx:02d}"))
        db.session.commit()

    # Page 1 is the bare /browse; ?page=1 now 301s there (KAN-296).
    first = client.get("/browse")
    assert first.status_code == 200
    first_body = first.get_data(as_text=True)
    assert "Page 1 of 2" in first_body

    second = client.get("/browse?page=2")
    assert second.status_code == 200
    second_body = second.get_data(as_text=True)
    assert "Page 2 of 2" in second_body
    assert '<link rel="canonical" href="http://localhost/browse?page=2">' in second_body


def test_browse_uses_joinedload_and_avoids_n_plus_one(app, client):
    """Eagerly loading Recipe.user keeps queries constant regardless of row count."""
    with app.app_context():
        for idx in range(5):
            owner = User(email=f"chef-{idx}@example.com", name=f"Chef {idx}")
            db.session.add(owner)
            db.session.flush()
            db.session.add(_make_recipe(f"Owned {idx}", f"owned-{idx}", owner=owner))
        db.session.commit()

    select_count = 0

    @event.listens_for(db.engine, "before_cursor_execute")
    def _count(_conn, _cursor, statement, _params, _ctx, _exec):
        nonlocal select_count
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    try:
        resp = client.get("/browse")
    finally:
        event.remove(db.engine, "before_cursor_execute", _count)

    assert resp.status_code == 200
    # Expect a small, fixed number of SELECTs — count(*) + recipes+user join.
    # Anything above 5 means eager loading regressed and rows are loading users one-by-one.
    assert select_count <= 5, f"expected ≤5 SELECTs, got {select_count} (N+1 regression)"


def test_partial_recipe_omits_blank_metadata_and_formats_amount_ranges(app, client):
    with app.app_context():
        recipe = _make_recipe(
            "Flexible Pantry Soup",
            "flexible-pantry-soup",
            data={
                "name": "Flexible Pantry Soup",
                "ingredients": {
                    "soup": [
                        {"amount": [1], "units": "cup", "name": "lentils"},
                        {"amount": [1, 2], "units": "tbsp", "name": "lemon juice"},
                    ]
                },
            },
        )
        db.session.add(recipe)
        db.session.commit()

    body = client.get("/r/flexible-pantry-soup").get_data(as_text=True)

    assert "Prep m" not in body
    assert "Cook m" not in body
    assert "Serves </li>" not in body
    assert "1–</span>" not in body
    assert "1–2" in body


def test_public_recipe_filters_malformed_tags_from_json_ld(app, client):
    with app.app_context():
        recipe = _make_recipe(
            "Tagged Soup",
            "tagged-soup",
            data={
                "name": "Tagged Soup",
                "tags": ["vegan", 7, None, {"bad": "shape"}, " soup "],
            },
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/tagged-soup")

    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # "soup" is the recipeCategory, so keywords keeps only "vegan" (KAN-320).
    assert _json_ld_of_type(body, "Recipe")["keywords"] == "vegan"
    # KAN-389: each tag chip is a link to the tag's hub.
    assert '<a class="public-tag" href="/browse/tag/vegan">vegan</a>' in body
    assert '<a class="public-tag" href="/browse/tag/soup">soup</a>' in body
    assert ">7</a>" not in body and '<span class="public-tag">' not in body

    payload = client.get("/api/recipes/public/tagged-soup").get_json()
    assert payload["tags"] == ["vegan", "soup"]


@pytest.mark.parametrize("tags", ["not a list", 42, {"bad": "shape"}])
def test_public_recipe_ignores_non_list_tags(app, client, tags):
    with app.app_context():
        recipe = _make_recipe(
            "Malformed Tags",
            "malformed-tags",
            data={"name": "Malformed Tags", "tags": tags},
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/malformed-tags")

    assert resp.status_code == 200
    assert "public-recipe-tags" not in resp.get_data(as_text=True)
    assert client.get("/api/recipes/public/malformed-tags").get_json()["tags"] == []


@pytest.mark.parametrize(
    "ingredients",
    [
        [{"name": "not grouped"}],
        {"main": ["not an ingredient", None]},
    ],
)
def test_public_recipe_ignores_malformed_ingredient_shapes(app, client, ingredients):
    with app.app_context():
        recipe = _make_recipe(
            "Malformed Ingredients",
            "malformed-ingredients",
            data={
                "name": "Malformed Ingredients",
                "ingredients": ingredients,
            },
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/malformed-ingredients")

    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "public-recipe-ingredients" not in body
    assert '"recipeIngredient"' not in body


@pytest.mark.parametrize(
    "instructions",
    [
        "not a list",
        {"step": "not a list"},
        42,
        [None, 7, {"description": ""}],
    ],
)
def test_public_recipe_ignores_malformed_instruction_shapes(app, client, instructions):
    with app.app_context():
        recipe = _make_recipe(
            "Malformed Instructions",
            "malformed-instructions",
            data={
                "name": "Malformed Instructions",
                "instructions": instructions,
            },
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/malformed-instructions")

    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "public-recipe-instructions" not in body
    assert '"recipeInstructions"' not in body

    payload = client.get("/api/recipes/public/malformed-instructions").get_json()
    assert payload["instructions"] == []


def test_sitemap_lists_only_public_routes(app, client):
    with app.app_context():
        db.session.add_all(
            [
                _make_recipe("Public One", "public-one"),
                _make_recipe("Public Two", "public-two"),
                _make_recipe("Private", "private", public=False),
            ]
        )
        db.session.commit()

    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert resp.mimetype == "application/xml"
    body = resp.get_data(as_text=True)
    assert "http://localhost/" in body
    assert "http://localhost/browse" in body
    assert "http://localhost/r/public-one" in body
    assert "http://localhost/r/public-two" in body
    assert "http://localhost/r/private" not in body


def test_sitemap_lists_the_about_page_and_the_footer_links_it(app, client):
    """KAN-272: /about (served by Express) is in the sitemap and every SSR footer."""
    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    assert "<loc>http://localhost/about</loc>" in sitemap

    browse = client.get("/browse").get_data(as_text=True)
    assert '<a href="/about">About</a>' in browse


def test_sitemap_selects_only_slug_and_timestamps(app, client):
    with app.app_context():
        db.session.add(
            _make_recipe(
                "Large Public Image",
                "large-public-image",
                data={"name": "Large Public Image", "ai_image_data": "x" * 100_000},
            )
        )
        db.session.commit()

    statements = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, params, _ctx, _exec):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, params))

    try:
        resp = client.get("/sitemap.xml")
    finally:
        event.remove(db.engine, "before_cursor_execute", _capture)

    assert resp.status_code == 200
    recipe_queries = [
        (statement, params) for statement, params in statements if "FROM recipe" in statement
    ]
    assert recipe_queries
    # KAN-274: the hub entries read exactly one JSON path (the tags) out of
    # data; no other extraction or full-blob reference is allowed.
    tag_path = "JSON_EXTRACT(recipe.data, ?)"
    assert sum(statement.count(tag_path) for statement, _ in recipe_queries) == 1
    assert all(
        "recipe.data" not in statement.replace(tag_path, "") for statement, _ in recipe_queries
    )
    json_path_params = [
        param
        for _statement, params in recipe_queries
        for param in params
        if isinstance(param, str) and param.startswith("$.")
    ]
    assert len(json_path_params) == 1
    assert re.fullmatch(r'\$\.(?:"tags"|tags)', json_path_params[0])


def test_public_recipe_image_served_without_session(app, client):
    """A public recipe's image should be fetchable by anyone."""
    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    with app.app_context():
        recipe = _make_recipe(
            "Public With Image",
            "public-with-image",
            data={
                "name": "Public With Image",
                "ai_image_data": base64.b64encode(png_bytes).decode("ascii"),
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    resp = client.get(f"/api/recipes/{recipe_id}/image")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.data == png_bytes
    assert resp.headers["Cache-Control"] == "public, max-age=86400"


def test_public_recipe_image_uses_stored_versioned_gcs_uri(app, client):
    gcs_uri = "gs://recipe-images/images/recipe-id/lease-token.png"
    png_bytes = b"\x89PNG\r\n\x1a\ngcs"
    with app.app_context():
        recipe = _make_recipe(
            "Public GCS Image",
            "public-gcs-image",
            data={
                "name": "Public GCS Image",
                "ai_image_gcs": gcs_uri,
                "ai_image_url": "/api/recipes/recipe-id/image",
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    with (
        patch("blueprints.generation_api_bp.GCS_BUCKET_NAME", "recipe-images"),
        patch(
            "services.gcs_service.download_image",
            return_value=png_bytes,
        ) as download,
    ):
        resp = client.get(f"/api/recipes/{recipe_id}/image")

    assert resp.status_code == 200
    assert resp.data == png_bytes
    download.assert_called_once_with("recipe-images", recipe_id, gcs_uri)


def test_private_recipe_image_still_requires_ownership(app, client):
    png_bytes = b"\x89PNG\r\n\x1a\nsecret"
    with app.app_context():
        recipe = _make_recipe(
            "Private With Image",
            "private-with-image",
            public=False,
            data={
                "name": "Private With Image",
                "ai_image_data": base64.b64encode(png_bytes).decode("ascii"),
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    resp = client.get(f"/api/recipes/{recipe_id}/image")
    assert resp.status_code == 404


def test_cached_private_recipe_image_still_requires_ownership(app, client, monkeypatch):
    png_bytes = b"\x89PNG\r\n\x1a\ncached-secret"
    with app.app_context():
        recipe = _make_recipe(
            "Cached Private Image",
            "cached-private-image",
            public=False,
            data={"name": "Cached Private Image"},
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    monkeypatch.setattr("blueprints.generation_api_bp.safe_get", lambda _key: png_bytes)

    resp = client.get(f"/api/recipes/{recipe_id}/image")
    assert resp.status_code == 404


def test_cached_private_recipe_image_is_not_stored_by_clients(app, client, monkeypatch):
    png_bytes = b"\x89PNG\r\n\x1a\ncached-secret"
    with app.app_context():
        owner = User(email="image-owner@example.com", name="Image Owner")
        db.session.add(owner)
        db.session.commit()
        recipe = _make_recipe(
            "Owned Cached Image",
            "owned-cached-image",
            public=False,
            owner=owner,
            data={"name": "Owned Cached Image"},
        )
        db.session.add(recipe)
        db.session.commit()
        owner_id = owner.id
        recipe_id = recipe.id

    with client.session_transaction() as flask_session:
        flask_session["user_id"] = owner_id

    monkeypatch.setattr("blueprints.generation_api_bp.safe_get", lambda _key: png_bytes)

    resp = client.get(f"/api/recipes/{recipe_id}/image")
    assert resp.status_code == 200
    assert resp.data == png_bytes
    assert resp.headers["Cache-Control"] == "private, no-store"


def test_public_recipe_json_returns_save_payload(app, client):
    with app.app_context():
        recipe = _make_recipe(
            "Thai Peanut Noodles",
            "thai-peanut-noodles",
            data={
                "name": "Thai Peanut Noodles",
                "description": "Creamy noodles",
                "prepTime": 10,
                "cookTime": 20,
                "servings": 4,
                "ingredients": {"wet": [], "dry": [], "other": []},
                "instructions": ["Boil noodles"],
                "tags": ["thai"],
                "stock_image_url": "https://img.example/stock.jpg",
            },
        )
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/api/recipes/public/thai-peanut-noodles")
    assert resp.status_code == 200
    assert resp.mimetype == "application/json"
    payload = resp.get_json()
    assert payload["name"] == "Thai Peanut Noodles"
    assert payload["description"] == "Creamy noodles"
    assert payload["instructions"] == ["Boil noodles"]
    assert payload["stock_image_url"] == "https://img.example/stock.jpg"


def test_public_recipe_json_404_for_private_or_missing(app, client):
    with app.app_context():
        db.session.add(_make_recipe("Secret Stew", "secret-stew", public=False))
        db.session.commit()

    assert client.get("/api/recipes/public/secret-stew").status_code == 404
    assert client.get("/api/recipes/public/never-existed").status_code == 404


def test_public_recipe_page_links_save_cta_to_spa_save_url(app, client):
    with app.app_context():
        recipe = _make_recipe("Thai Peanut Noodles", "thai-peanut-noodles")
        db.session.add(recipe)
        db.session.commit()

    resp = client.get("/r/thai-peanut-noodles")
    body = resp.get_data(as_text=True)
    assert "/?save=thai-peanut-noodles#kitchen" in body


# ---------------------------------------------------------------------------
# KAN-215: saved-copy image fallback from source recipe
# ---------------------------------------------------------------------------


def test_saved_copy_inherits_source_ai_image_via_fallback(app, client):
    """A published saved copy with no image of its own falls back to the
    source recipe's AI image (via source_recipe_id) on /r/<slug>."""
    with app.app_context():
        source = _make_recipe(
            "Original Curry",
            "original-curry",
            data={
                "name": "Original Curry",
                "description": "Has an AI image.",
                "ai_image_gcs": "gs://bucket/curry/v1.png",
            },
        )
        db.session.add(source)
        db.session.flush()

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Original Curry",
            slug="my-original-curry-copy",
            is_public=True,
            source_slug="original-curry",
            source_recipe_id=source.id,
            data={"name": "Original Curry", "description": "Saved copy."},
        )
        db.session.add(copy)
        db.session.commit()
        source_id = source.id

    resp = client.get("/r/my-original-curry-copy")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # The og:image and hero should use the source's image endpoint
    expected_url = f"/api/recipes/{source_id}/image"
    assert expected_url in body


def test_saved_copy_inherits_source_stock_image_via_fallback(app, client):
    """A published saved copy falls back to the source's stock_image_url."""
    with app.app_context():
        source = _make_recipe(
            "Stock Photo Stew",
            "stock-photo-stew",
            data={
                "name": "Stock Photo Stew",
                "description": "Has a stock image.",
                "stock_image_url": "https://img.example/stew.jpg",
            },
        )
        db.session.add(source)
        db.session.flush()

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Stock Photo Stew",
            slug="my-stock-stew-copy",
            is_public=True,
            source_slug="stock-photo-stew",
            source_recipe_id=source.id,
            data={"name": "Stock Photo Stew", "description": "Saved copy."},
        )
        db.session.add(copy)
        db.session.commit()

    resp = client.get("/r/my-stock-stew-copy")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "https://img.example/stew.jpg" in body


def test_saved_copy_with_own_image_does_not_fall_back(app, client):
    """A copy that already has its own image must use it, not the source's."""
    with app.app_context():
        source = _make_recipe(
            "Source Dish",
            "source-dish",
            data={
                "name": "Source Dish",
                "description": "Source.",
                "stock_image_url": "https://img.example/source.jpg",
            },
        )
        db.session.add(source)
        db.session.flush()

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Source Dish",
            slug="my-source-dish-copy",
            is_public=True,
            source_slug="source-dish",
            source_recipe_id=source.id,
            data={
                "name": "Source Dish",
                "description": "Copy with own image.",
                "stock_image_url": "https://img.example/copy-own.jpg",
            },
        )
        db.session.add(copy)
        db.session.commit()

    resp = client.get("/r/my-source-dish-copy")
    assert resp.status_code == 200
    body = _without_related(resp.get_data(as_text=True))
    assert "https://img.example/copy-own.jpg" in body
    assert "https://img.example/source.jpg" not in body


def test_saved_copy_falls_back_via_source_slug_when_no_fk(app, client):
    """Legacy copies with source_slug but no source_recipe_id still resolve."""
    with app.app_context():
        source = _make_recipe(
            "Legacy Source",
            "legacy-source",
            data={
                "name": "Legacy Source",
                "description": "Has image.",
                "ai_image_gcs": "gs://bucket/legacy/v1.png",
            },
        )
        # Pin created_at explicitly: the slug arm of _resolve_source_for_image
        # requires source.created_at strictly < copy.created_at, so relying on
        # the default=datetime.utcnow ordering makes this test race the
        # microsecond clock.
        source.created_at = datetime(2026, 1, 1, 12, 0, 0)
        db.session.add(source)
        db.session.flush()

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Legacy Source",
            slug="legacy-copy",
            is_public=True,
            source_slug="legacy-source",
            source_recipe_id=None,  # FK never backfilled
            data={"name": "Legacy Source", "description": "Legacy copy."},
            created_at=datetime(2026, 6, 1, 12, 0, 0),
        )
        db.session.add(copy)
        db.session.commit()
        source_id = source.id

    resp = client.get("/r/legacy-copy")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    expected_url = f"/api/recipes/{source_id}/image"
    assert expected_url in body


def test_saved_copy_no_fallback_when_source_deleted(app, client):
    """When the source recipe is gone, the copy shows no image (not crash)."""
    with app.app_context():
        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Orphaned Copy",
            slug="orphaned-copy",
            is_public=True,
            source_slug="deleted-source",
            source_recipe_id=None,  # source deleted, FK set NULL
            data={"name": "Orphaned Copy", "description": "Source gone."},
        )
        db.session.add(copy)
        db.session.commit()

    resp = client.get("/r/orphaned-copy")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # Page renders without crashing
    assert "Orphaned Copy" in body
    # No og:image emitted — the template omits it when image_url is None
    assert "og:image" not in body


def test_saved_copy_no_fallback_when_source_unpublished(app, client):
    """A private source's image must NOT leak into a public copy's og:image.

    If the source is unpublished after copies were made, _resolve_source_for_image
    must return None — otherwise the copy's page emits a /api/recipes/<source>/image
    URL that 404s for anonymous visitors (and leaks a stock_image_url for a
    private recipe).
    """
    with app.app_context():
        source = Recipe(
            id=str(uuid.uuid4()),
            name="Now-Private Source",
            slug="now-private-source",
            is_public=False,  # unpublished after the copy was saved
            data={
                "name": "Now-Private Source",
                "description": "Was public, now private.",
                "ai_image_gcs": "gs://bucket/private/img.png",
                "stock_image_url": "https://img.example/private-stock.jpg",
            },
        )
        db.session.add(source)
        db.session.flush()

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Now-Private Source",
            slug="copy-of-now-private",
            is_public=True,
            source_slug="now-private-source",
            source_recipe_id=source.id,  # FK resolves, but source is private
            data={"name": "Now-Private Source", "description": "Copy."},
        )
        db.session.add(copy)
        db.session.commit()
        source_id = source.id

    resp = client.get("/r/copy-of-now-private")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # The source's image endpoint must NOT appear
    assert f"/api/recipes/{source_id}/image" not in body
    # The source's stock_image_url must NOT leak either
    assert "https://img.example/private-stock.jpg" not in body
    # Page still renders the recipe content
    assert "Now-Private Source" in body


def test_save_flow_does_not_persist_inherited_stock_image_url(app):
    """The repository strips the source stock URL sent by the SPA save flow.

    The frontend maps the public recipe's stock_image_url into the saved-copy
    payload. Merely avoiding a second server-side copy is insufficient: the
    inherited value must be removed before the new recipe data is persisted.
    """
    from repositories import db_recipe_repository

    with app.app_context():
        # Create a public source with a stock image
        source = Recipe(
            id="src-stock-001",
            name="Stock Source",
            slug="stock-source",
            is_public=True,
            data={
                "name": "Stock Source",
                "description": "Has stock image.",
                "stock_image_url": "https://img.example/stock-original.jpg",
            },
        )
        db.session.add(source)
        db.session.commit()

        # Save a copy via the repository (the real save flow)
        copy_data = {
            "id": "copy-stock-001",
            "name": "Stock Source",
            "sourceSlug": "stock-source",
            # Mirrors buildSavedRecipeFromPublic: the source stock image is
            # already present in the client payload.
            "stock_image_url": "https://img.example/stock-original.jpg",
        }
        owner = User(email="saver@example.com", name="Saver")
        db.session.add(owner)
        db.session.commit()

        recipe = db_recipe_repository.create_recipe(copy_data, user_id=owner.id)

        assert recipe is not None
        # The source's stock_image_url must NOT be copied onto the copy.
        # Persisting it made an inherited URL indistinguishable from one the
        # copy genuinely owns, so _recipe_image_url returned it before ever
        # resolving the source — pinning the copy to the stock image even
        # after the source gained an AI image.
        assert recipe.data.get("stock_image_url") is None
        # The source_recipe_id FK must still be set — provenance is the part
        # the save flow does persist.
        assert recipe.source_recipe_id == "src-stock-001"


def test_update_cannot_repersist_an_inherited_stock_image(app):
    """A payload echo must not re-pin a saved copy to the source's stock image.

    Stripping only on create would leave any later PUT that echoes the payload
    free to write the inherited URL back onto the copy — the same regression,
    one request later. The SPA posts the recipe data it is displaying, which
    for a save IS the source's blob, so this is a live path rather than a
    theoretical one.
    """
    from repositories import db_recipe_repository

    with app.app_context():
        source = Recipe(
            id="src-update-001",
            name="Update Source",
            slug="update-source",
            is_public=True,
            data={
                "name": "Update Source",
                "description": "Source.",
                "stock_image_url": "https://img.example/source-stock.jpg",
            },
        )
        db.session.add(source)
        owner = User(email="updater@example.com", name="Updater")
        db.session.add(owner)
        db.session.commit()

        copy = db_recipe_repository.create_recipe(
            {
                "id": "copy-update-001",
                "name": "Update Source",
                "sourceSlug": "update-source",
            },
            user_id=owner.id,
        )
        assert copy is not None
        assert copy.data.get("stock_image_url") is None

        # The SPA echoes back the blob it is holding, stock URL included.
        updated = db_recipe_repository.update_recipe(
            "copy-update-001",
            {
                "name": "Update Source",
                "description": "Edited.",
                "stock_image_url": "https://img.example/source-stock.jpg",
            },
            user_id=owner.id,
        )
        assert updated is not None
        assert updated.data.get("stock_image_url") is None
        # The edit itself still lands.
        assert updated.data.get("description") == "Edited."


def test_slug_fallback_ignores_recipe_created_after_the_copy(app, client):
    """A reused slug must not attribute an unrelated recipe as the source.

    ``source_recipe_id`` is ON DELETE SET NULL and slugs are reusable once
    freed, so after the source is deleted the copy looks exactly like a legacy
    never-backfilled copy. If an unrelated public recipe later takes the freed
    slug, the slug fallback would attribute its image to the copy across
    og:image, the hero img, JSON-LD and the Pinterest pin at once.

    A source must predate the copy made from it, so the newer impostor is
    refused and the page renders with no image at all.
    """
    with app.app_context():
        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Orphaned Copy",
            slug="orphaned-copy",
            is_public=True,
            source_slug="freed-slug",
            source_recipe_id=None,  # source deleted -> FK cleared by SET NULL
            data={"name": "Orphaned Copy", "description": "Source is gone."},
            created_at=datetime(2026, 1, 1, 12, 0, 0),
        )
        db.session.add(copy)

        # Unrelated recipe that later grabbed the freed slug.
        impostor = Recipe(
            id=str(uuid.uuid4()),
            name="Unrelated Later Recipe",
            slug="freed-slug",
            is_public=True,
            data={
                "name": "Unrelated Later Recipe",
                "description": "Took the freed slug.",
                "ai_image_gcs": "gs://bucket/impostor/img.png",
                "stock_image_url": "https://img.example/impostor-stock.jpg",
            },
            created_at=datetime(2026, 6, 1, 12, 0, 0),  # AFTER the copy
        )
        db.session.add(impostor)
        db.session.commit()
        impostor_id = impostor.id

    resp = client.get("/r/orphaned-copy")
    assert resp.status_code == 200
    body = _without_related(resp.get_data(as_text=True))
    # The impostor must not be attributed as the source, on any surface.
    assert f"/api/recipes/{impostor_id}/image" not in body
    assert "https://img.example/impostor-stock.jpg" not in body
    assert "og:image" not in body
    # The page itself still renders.
    assert "Orphaned Copy" in body


def test_slug_fallback_still_resolves_a_genuinely_older_source(app, client):
    """The causality guard must not regress the case the fallback exists for.

    A legacy copy whose FK was never backfilled still gets its image from a
    source that genuinely predates it.
    """
    with app.app_context():
        source = Recipe(
            id=str(uuid.uuid4()),
            name="Legacy Source",
            slug="legacy-source",
            is_public=True,
            data={
                "name": "Legacy Source",
                "description": "The real source.",
                "stock_image_url": "https://img.example/legacy-stock.jpg",
            },
            created_at=datetime(2026, 1, 1, 12, 0, 0),  # BEFORE the copy
        )
        db.session.add(source)

        copy = Recipe(
            id=str(uuid.uuid4()),
            name="Legacy Copy",
            slug="legacy-copy",
            is_public=True,
            source_slug="legacy-source",
            source_recipe_id=None,  # never backfilled
            data={"name": "Legacy Copy", "description": "Copy."},
            created_at=datetime(2026, 6, 1, 12, 0, 0),
        )
        db.session.add(copy)
        db.session.commit()

    resp = client.get("/r/legacy-copy")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # The genuine source's image IS used.
    assert "https://img.example/legacy-stock.jpg" in body


# ── KAN-195: a regenerated photo must reach /r/<slug> without a 24h wait ──────
#
# /api/recipes/<id>/image answers a public recipe with
# `Cache-Control: public, max-age=86400` (generation_api_bp), and its URL never
# changes across regenerations — the worker writes the same
# `/api/recipes/<id>/image` every time. So every browser and CDN that had
# already fetched the old bytes kept serving them for up to a day: the new photo
# was live on the server (the worker invalidates the Valkey entry) and invisible
# on the public page.
#
# The fix is a `?v=<marker>` on the RENDERED url only. These tests pin the
# properties that make it work, and the one that keeps it from re-opening the
# KAN-243 persistence trap.


def _og_image(body: str) -> str | None:
    match = re.search(r'<meta property="og:image" content="([^"]+)">', body)
    return html.unescape(match.group(1)) if match else None


def _image_recipe(slug: str, *, timestamp: str):
    # Return type left inferred, matching the untyped `_make_recipe` it wraps.
    return _make_recipe(
        f"Photo {slug}",
        slug,
        data={
            "name": f"Photo {slug}",
            "description": "Has a photo.",
            "ai_image_gcs": "gs://bucket/recipe/v1.png",
            "ai_metadata": {"image_generation": {"success": True, "timestamp": timestamp}},
        },
    )


def test_rendered_image_url_changes_when_the_image_is_regenerated(app, client):
    """The whole point: a new photo means a new URL, so caches cannot hide it."""
    with app.app_context():
        recipe = _image_recipe("regen-pie", timestamp="2026-08-01T10:00:00")
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    before = _og_image(client.get("/r/regen-pie").get_data(as_text=True))
    assert before is not None
    assert re.fullmatch(
        rf"http://localhost/api/recipes/{re.escape(recipe_id)}/image\?v=[0-9a-f]+",
        before,
    ), before

    # Regenerate: the worker stores the new object at a versioned GCS URI and
    # rewrites the generation metadata (worker_api_bp).
    with app.app_context():
        stored = db.session.get(Recipe, recipe_id)
        data = dict(stored.data)
        data["ai_image_gcs"] = "gs://bucket/recipe/v2.png"
        data["ai_metadata"] = {
            "image_generation": {"success": True, "timestamp": "2026-08-02T11:30:00"}
        }
        stored.data = data
        db.session.commit()

    after = _og_image(client.get("/r/regen-pie").get_data(as_text=True))
    assert after != before, "regenerated image kept the old URL — caches will serve stale bytes"
    # Same resource, different cache key.
    assert after.split("?")[0] == before.split("?")[0]


def test_rendered_image_url_changes_when_failed_gcs_fallback_changes(app, client):
    """A fallback-only PUT must also move the browser/CDN cache key."""
    old_payload = base64.b64encode(b"old-fallback").decode("ascii")
    new_payload = base64.b64encode(b"new-fallback").decode("ascii")
    with app.app_context():
        recipe = _make_recipe(
            "Fallback Photo",
            "fallback-photo",
            data={
                "name": "Fallback Photo",
                "description": "Retains a GCS URI and a legacy fallback.",
                "ai_image_gcs": "gs://bucket/recipe/unchanged.png",
                "ai_image_data": old_payload,
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    before = _og_image(client.get("/r/fallback-photo").get_data(as_text=True))

    with app.app_context():
        stored = db.session.get(Recipe, recipe_id)
        stored.data = {**stored.data, "ai_image_data": new_payload}
        db.session.commit()

    after = _og_image(client.get("/r/fallback-photo").get_data(as_text=True))
    assert before is not None and after is not None
    assert after != before, "changed fallback kept the old public cache URL"
    assert after.split("?")[0] == before.split("?")[0]


def test_rendered_image_url_is_stable_when_the_image_is_not_regenerated(app, client):
    """A marker that churns on every render would defeat the 24h cache entirely."""
    with app.app_context():
        recipe = _image_recipe("stable-pie", timestamp="2026-08-01T10:00:00")
        db.session.add(recipe)
        db.session.commit()

    first = _og_image(client.get("/r/stable-pie").get_data(as_text=True))
    second = _og_image(client.get("/r/stable-pie").get_data(as_text=True))
    assert first == second


def test_rendered_image_url_falls_back_to_updated_at_for_legacy_rows(app, client):
    """Rows predating ai_metadata.image_generation still get a marker."""
    with app.app_context():
        recipe = _make_recipe(
            "Legacy Photo",
            "legacy-photo",
            data={
                "name": "Legacy Photo",
                "description": "Predates the generation stamp.",
                "ai_image_gcs": "gs://bucket/recipe/v1.png",
            },
        )
        recipe.updated_at = datetime(2026, 7, 1, 9, 0, 0)
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    url = _og_image(client.get("/r/legacy-photo").get_data(as_text=True))
    assert re.fullmatch(
        rf"http://localhost/api/recipes/{re.escape(recipe_id)}/image\?v=[0-9a-f]+", url
    ), url


def test_rendered_image_url_does_not_version_an_external_stock_image(app, client):
    """Not our host, not our cache, and a param could break a signed URL."""
    with app.app_context():
        recipe = _make_recipe(
            "Stock Photo",
            "stock-photo",
            data={
                "name": "Stock Photo",
                "description": "External image.",
                "stock_image_url": "https://img.example/stock.jpg",
            },
        )
        db.session.add(recipe)
        db.session.commit()

    assert (
        _og_image(client.get("/r/stock-photo").get_data(as_text=True))
        == "https://img.example/stock.jpg"
    )


def test_save_payload_keeps_the_canonical_image_url(app, client):
    """The KAN-243 trap, held shut.

    /api/recipes/public/<slug> becomes the SPA's `ai_image_url`, which is
    PERSISTED — and `saveNotes` POSTs the whole recipe back, so a display-only
    marker written here would return as the canonical URL. Versioning is a
    render concern; this payload must stay clean.
    """
    with app.app_context():
        recipe = _image_recipe("payload-pie", timestamp="2026-08-01T10:00:00")
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    payload = client.get("/api/recipes/public/payload-pie").get_json()
    assert payload["ai_image_url"] == f"http://localhost/api/recipes/{recipe_id}/image"
    assert "?v=" not in payload["ai_image_url"]
    assert "?v=" not in payload["image"]


def test_versioned_url_marker_does_not_leak_the_raw_timestamp(app, client):
    """The marker is a hash. A public URL is not where worker run times belong."""
    with app.app_context():
        recipe = _image_recipe("opaque-pie", timestamp="2026-08-01T10:00:00")
        db.session.add(recipe)
        db.session.commit()

    url = _og_image(client.get("/r/opaque-pie").get_data(as_text=True))
    assert "2026-08-01" not in url


def test_saved_copy_versions_from_the_source_row(app, client):
    """A copy's photo bytes belong to the SOURCE, so the marker must too.

    Reading the copy's own row here would pin the URL to a marker that never
    moves when the source regenerates — exactly the bug, one level of
    indirection down.
    """
    with app.app_context():
        source = _image_recipe("source-pie", timestamp="2026-08-01T10:00:00")
        db.session.add(source)
        db.session.commit()
        source_id = source.id

        copy = _make_recipe(
            "Copy Pie",
            "copy-pie",
            data={"name": "Copy Pie", "description": "Saved from the source."},
        )
        copy.source_recipe_id = source_id
        db.session.add(copy)
        db.session.commit()

    before = _og_image(client.get("/r/copy-pie").get_data(as_text=True))
    assert f"/api/recipes/{source_id}/image?v=" in before

    with app.app_context():
        stored = db.session.get(Recipe, source_id)
        data = dict(stored.data)
        data["ai_image_gcs"] = "gs://bucket/recipe/v2.png"
        data["ai_metadata"] = {
            "image_generation": {"success": True, "timestamp": "2026-08-02T11:30:00"}
        }
        stored.data = data
        db.session.commit()

    after = _og_image(client.get("/r/copy-pie").get_data(as_text=True))
    assert after != before


def test_rendered_image_versions_when_gcs_field_is_non_string_but_data_is_valid(app, client):
    """Guards the _serves_own_image_bytes / _image_version_token invariant.

    A legacy/corrupt row whose ``ai_image_gcs`` is truthy-but-not-a-string (e.g.
    an int from a bad migration) with a valid base64 ``ai_image_data`` used to
    slip through: ``_serves_own_image_bytes`` said "yes, we serve this" while
    ``_image_version_token`` returned None (short-circuit picked the non-string
    first), so the rendered URL had no ``?v=`` marker and any CDN/browser cache
    of the previous bytes would linger for the full 24h max-age.
    """
    with app.app_context():
        recipe = _make_recipe(
            "Odd Photo",
            "odd-photo",
            data={
                "name": "Odd Photo",
                "description": "Legacy row with a non-string gcs field.",
                "ai_image_gcs": 12345,
                "ai_image_data": base64.b64encode(b"\x89PNGodd").decode("ascii"),
            },
        )
        db.session.add(recipe)
        db.session.commit()
        recipe_id = recipe.id

    url = _og_image(client.get("/r/odd-photo").get_data(as_text=True))
    assert url is not None
    assert re.fullmatch(
        rf"http://localhost/api/recipes/{re.escape(recipe_id)}/image\?v=[0-9a-f]+", url
    ), url


# ── Pinterest pin text (KAN-284) ─────────────────────────────────────────────


def _pinterest_description_param(body: str) -> str:
    match = re.search(r'href="(https://www\.pinterest\.com/pin/create/button/\?[^"]+)"', body)
    assert match, "no Pinterest share link in page"
    return parse_qs(urlsplit(html.unescape(match.group(1))).query)["description"][0]


def test_pin_description_leads_with_name_then_sentence_then_keywords():
    text = _pin_description(
        "Smoky Tofu Tacos",
        "Charred tortillas with smoky tofu. Ready in 20 minutes.",
        ["Tacos", "vegan", "Dinner", "High-Protein", "Quick"],
    )
    assert text == (
        "Smoky Tofu Tacos — Charred tortillas with smoky tofu. "
        "Vegan recipe: Tacos, Dinner, High-Protein."
    )


def test_pin_description_skips_the_placeholder_description():
    assert _pin_description("Plain Oats", DEFAULT_RECIPE_DESCRIPTION, []) == (
        "Plain Oats. Vegan recipe."
    )


def test_pin_description_dedupes_tags_and_skips_blanks():
    text = _pin_description("Soup", "Warm.", ["   ", "VEGAN", "soup", "Soup", "winter"])
    assert text.endswith("Vegan recipe: soup, winter.")


def test_pin_description_fits_500_and_keeps_the_keyword_tail():
    long_sentence = " ".join(["word"] * 200) + "."
    text = _pin_description("Long Recipe", long_sentence, ["breakfast", "brunch"])
    assert len(text) <= 500
    assert text.endswith("Vegan recipe: breakfast, brunch.")
    assert "…" in text


def test_pin_description_omits_an_unbroken_token_instead_of_splitting_it():
    text = _pin_description("N" * 200, "x" * 600, ["soup"])
    assert "x" not in text
    assert len(text) <= 500
    assert text.endswith("… Vegan recipe: soup.")


def test_pin_description_skips_oversized_tags_so_the_tail_survives():
    # Tags have no schema length limit; with three 300-char tags the old tail
    # alone passed 500 and the final cap cut it. Tags that do not fit are skipped.
    huge = ["x" * 300, "y" * 300, "z" * 300]
    long_sentence = " ".join(["word"] * 200) + "."
    text = _pin_description("N" * 200, long_sentence, [*huge, "soup"])
    assert len(text) <= 500
    assert text.endswith("Vegan recipe: soup.")
    assert not any(tag in text for tag in huge)

    only_huge = _pin_description("Stew", "Hearty.", huge)
    assert only_huge == "Stew — Hearty. Vegan recipe."


@pytest.mark.parametrize("description", ["Warm, cozy, comforting,", "Warm; cozy;", "Serve with:"])
def test_pin_description_does_not_stack_a_stop_on_trailing_punctuation(description):
    # KAN-291: "comforting," used to render as "comforting,." in the pin text.
    text = _pin_description("Stew", description, [])
    sentence = text.removeprefix("Stew — ").removesuffix(" Vegan recipe.")
    assert sentence == description.rstrip(",;: ") + "."


@pytest.mark.parametrize("name", ["Yum!", "Ready?", "Recipe X.", "Yum…"])
def test_pin_description_does_not_double_a_name_ending_stop(name):
    assert _pin_description(name, DEFAULT_RECIPE_DESCRIPTION, []) == f"{name} Vegan recipe."


@pytest.mark.parametrize(
    ("description", "first_sentence"),
    [
        ("Uses e.g. 20 mins vs. store-bought. Serve hot.", "Uses e.g. 20 mins vs. store-bought."),
        ("Ask Mr. Smith for help. Serve hot.", "Ask Mr. Smith for help."),
        ("A U.S. favorite. Serve hot.", "A U.S. favorite."),
        ("Cook until tender. serve immediately.", "Cook until tender."),
    ],
)
def test_pin_description_finds_the_first_sentence_without_splitting_abbreviations(
    description, first_sentence
):
    text = _pin_description("Chili", description, [])
    assert text == f"Chili — {first_sentence} Vegan recipe."


def test_pin_description_skips_a_whitespace_padded_placeholder():
    padded = f"  {DEFAULT_RECIPE_DESCRIPTION}  "
    assert _pin_description("Plain Oats", padded, []) == "Plain Oats. Vegan recipe."


def test_recipe_page_pins_with_keyword_description(app, client):
    with app.app_context():
        recipe = _make_recipe(
            "Keyword Curry",
            "keyword-curry",
            data={
                "name": "Keyword Curry",
                "description": "A coconut curry with chickpeas. Serve with rice.",
                "tags": ["curry", "dinner"],
                "ai_image_data": base64.b64encode(b"\x89PNGpin").decode("ascii"),
            },
        )
        db.session.add(recipe)
        db.session.commit()

    body = client.get("/r/keyword-curry").get_data(as_text=True)
    expected = "Keyword Curry — A coconut curry with chickpeas. Vegan recipe: curry, dinner."
    assert _pinterest_description_param(body) == expected
    assert f'data-pin-description="{html.escape(expected)}"' in body


# ── KAN-433: the site Organization and its social profiles ─────────────────

SITE_PROFILES = [
    "https://www.facebook.com/tasteslikegood.org",
    "https://www.instagram.com/tasteslikegooddotorg/",
    "https://www.pinterest.com/tasteslikegood/",
]


def _json_ld_blocks(body: str) -> list[dict]:
    return [
        json.loads(html.unescape(block))
        for block in re.findall(
            r'<script type="application/ld\+json">(.*?)</script>', body, re.DOTALL
        )
    ]


def _json_ld_of_type(body: str, ld_type: str) -> dict:
    (found,) = [block for block in _json_ld_blocks(body) if block.get("@type") == ld_type]
    return found


def test_site_social_profiles_match_the_cookbook_list():
    assert list(SITE_SOCIAL_PROFILES) == SITE_PROFILES


def test_recipe_json_ld_names_the_site_as_publisher_and_fallback_author(app, client):
    with app.app_context():
        db.session.add(_make_recipe("Lentil Soup", "lentil-soup"))
        db.session.commit()

    body = client.get("/r/lentil-soup").get_data(as_text=True)
    recipe = _json_ld_of_type(body, "Recipe")

    site = {
        "@type": "Organization",
        "name": "Tasteslikegood.org",
        "url": "http://localhost/",
        "sameAs": SITE_PROFILES,
    }
    assert recipe["publisher"] == site
    # No owner name, so the site is the author too.
    assert recipe["author"] == site


def test_recipe_json_ld_keeps_a_named_owner_as_author(app, client):
    with app.app_context():
        # Not user id 1: that is the site account, named by utils.brand_author (KAN-434).
        owner = User(id=2, email="owner-433@example.com", name="Sam Cook")
        db.session.add(owner)
        db.session.flush()
        db.session.add(_make_recipe("Owner Stew", "owner-stew", owner=owner))
        db.session.commit()

    body = client.get("/r/owner-stew").get_data(as_text=True)
    recipe = _json_ld_of_type(body, "Recipe")

    assert recipe["author"] == {"@type": "Person", "name": "Sam Cook"}
    assert recipe["publisher"]["sameAs"] == SITE_PROFILES


@pytest.mark.parametrize("path", ["/browse", "/browse/tag/dessert"])
def test_collection_pages_name_the_site_as_publisher(app, client, path):
    with app.app_context():
        # KAN-389: a hub page exists only while a recipe carries its tag.
        db.session.add(
            _make_recipe(
                "Publisher Cake",
                "publisher-cake",
                data={"name": "Publisher Cake", "tags": ["dessert"]},
            )
        )
        db.session.commit()
    body = client.get(path).get_data(as_text=True)
    page = _json_ld_of_type(body, "CollectionPage")

    assert page["publisher"]["@type"] == "Organization"
    assert page["publisher"]["url"] == "http://localhost/"
    assert page["publisher"]["sameAs"] == SITE_PROFILES


# ── KAN-320: step names, step anchors, keywords without category/cuisine ────


def test_recipe_json_ld_steps_carry_a_name_and_an_anchor_url(app, client):
    steps = [
        "Make the Injera batter: Whisk teff flour and water until thin.",
        "Preheat the oven to 350°F. Line a baking sheet with parchment paper.",
        "Serve immediately",
    ]
    with app.app_context():
        db.session.add(
            _make_recipe(
                "Step Stew",
                "step-stew",
                data={"name": "Step Stew", "instructions": steps},
            )
        )
        db.session.commit()

    body = client.get("/r/step-stew").get_data(as_text=True)
    recipe = _json_ld_of_type(body, "Recipe")

    assert [step["name"] for step in recipe["recipeInstructions"]] == [
        "Make the Injera batter",
        "Preheat the oven to 350°F",
        "Serve immediately",
    ]
    assert [step["url"] for step in recipe["recipeInstructions"]] == [
        f"{recipe['url']}#step-{n}" for n in (1, 2, 3)
    ]
    assert [step["text"] for step in recipe["recipeInstructions"]] == steps
    # Every step url points at an element that exists on the page.
    for n in (1, 2, 3):
        assert f'id="step-{n}"' in body


@pytest.mark.parametrize(
    ("text", "name"),
    [
        # A long first sentence is cut at a word boundary.
        (
            "Cook the vegan bacon in a skillet over medium heat according to "
            "package instructions until crispy.",
            "Cook the vegan bacon in a skillet over medium heat…",
        ),
        # A ratio is not a heading.
        ("Mix at 1:2 ratio. Then rest.", "Mix at 1:2 ratio"),
        # A colon after the first sentence is not a heading either.
        ("Rest the dough. Then add: flour and salt.", "Rest the dough"),
    ],
)
def test_step_name_falls_back_to_the_first_sentence(text, name):
    assert _step_name(text) == name


@pytest.mark.parametrize("abbreviation", ["tbsp.", "tsp.", "oz.", "approx.", "Tbsp."])
def test_step_name_keeps_cooking_abbreviations_in_the_first_sentence(abbreviation):
    first_sentence = f"Add 1 {abbreviation} olive oil and stir until combined"
    assert _step_name(f"{first_sentence}. Then serve.") == first_sentence


def test_recipe_keywords_drop_category_and_cuisine_tags(app, client):
    with app.app_context():
        db.session.add(
            _make_recipe(
                "Thai Curry",
                "thai-curry",
                data={
                    "name": "Thai Curry",
                    "tags": ["vegan", "Thai", "dinner", "curry", "Vegan", "coconut"],
                },
            )
        )
        db.session.commit()

    recipe = _json_ld_of_type(client.get("/r/thai-curry").get_data(as_text=True), "Recipe")

    assert recipe["recipeCuisine"] == ["Thai"]
    assert recipe["recipeCategory"] == ["Dinner"]
    assert recipe["keywords"] == "vegan, curry, coconut"


def test_recipe_without_a_cuisine_tag_has_no_recipe_cuisine(app, client):
    with app.app_context():
        db.session.add(
            _make_recipe(
                "Plain Oats",
                "plain-oats",
                data={"name": "Plain Oats", "tags": ["vegan", "oats", "breakfast"]},
            )
        )
        db.session.commit()

    recipe = _json_ld_of_type(client.get("/r/plain-oats").get_data(as_text=True), "Recipe")

    assert "recipeCuisine" not in recipe
    assert recipe["keywords"] == "vegan, oats"
