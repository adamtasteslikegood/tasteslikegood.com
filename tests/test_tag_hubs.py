"""Curated tag hub pages /browse/tag/<slug> (KAN-274).

Covers:
- hub definitions: tag normalization, aliases, intro length, unique slugs
- a hub page: 200, self-canonical, indexable, newest first, public only,
  CollectionPage + BreadcrumbList
- KAN-389: a hub exists from one recipe; one with none is left out of the
  sitemap and of links and renders no page
- unknown hubs 404; trailing slash 301s
- hubs in the sitemap, on /browse, and in a recipe's breadcrumb

The hubs every other tag gets (KAN-389) are in test_generic_tag_hubs.py.
"""

import json
import re
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
import blueprints.public_bp as public_module  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from services.tag_hubs import TAG_HUBS, hubs_for_tags, normalize_tag  # noqa: E402

BASE = datetime(2026, 9, 1, 12, 0, 0)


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


@pytest.fixture
def client(app):
    return app.test_client()


def _add(slug, tags, *, public=True, days=0, recipe_id=None, **extra):
    recipe = Recipe(
        id=recipe_id or str(uuid.uuid4()),
        name=slug.replace("-", " ").title(),
        slug=slug,
        is_public=public,
        data={
            "name": slug,
            "description": f"{slug} description.",
            "tags": list(tags),
            **extra,
        },
        created_at=BASE + timedelta(days=days),
        updated_at=BASE + timedelta(days=days),
    )
    db.session.add(recipe)
    db.session.commit()
    return recipe.id


def _json_ld(body: str, type_name: str) -> dict:
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.S):
        data: dict = json.loads(block)
        if data.get("@type") == type_name:
            return data
    raise AssertionError(f"no {type_name} JSON-LD")


# ── definitions ──────────────────────────────────────────────────────────────


def test_normalize_tag_folds_case_hyphens_and_spacing():
    assert normalize_tag("  Gluten-Free ") == "gluten free"
    assert normalize_tag("Tex-Mex") == "tex mex"
    assert normalize_tag("Comfort   Food") == "comfort food"


def test_aliases_merge_related_tags_into_one_hub():
    assert [hub.slug for hub in hubs_for_tags(["Brunch"])] == ["breakfast"]
    assert [hub.slug for hub in hubs_for_tags(["tacos"])] == ["mexican"]
    assert [hub.slug for hub in hubs_for_tags(["Italian"])] == ["pasta"]
    assert [hub.slug for hub in hubs_for_tags(["High-Protein"])] == ["high-protein"]
    assert hubs_for_tags(["vegan", "plant based", 7, None]) == []


def test_hub_definitions_are_unique_and_have_real_intros():
    slugs = [hub.slug for hub in TAG_HUBS]
    assert len(slugs) == len(set(slugs))
    for hub in TAG_HUBS:
        assert 80 <= len(hub.intro.split()) <= 100, hub.slug
        assert "vegan" in hub.title.lower(), hub.slug
        assert re.fullmatch(r"[a-z]+(?:-[a-z]+)*", hub.slug), hub.slug


# ── the hub page ─────────────────────────────────────────────────────────────


def test_hub_page_lists_public_members_newest_first(app, client):
    with app.app_context():
        _add("old-stew", ["Dinner"], days=1)
        _add(
            "new-curry",
            ["dinner", "spicy"],
            days=5,
            ai_image_gcs="gs://bucket/new-curry.png",
        )
        _add("mid-pie", ["main course"], days=3)
        _add("private-roast", ["dinner"], public=False, days=9)
        _add("a-cookie", ["dessert"], days=7)

    resp = client.get("/browse/tag/dinner")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # KAN-389 (DESIGN-DEC-7): the heading carries the hub's recipe count.
    assert '<h1>Vegan Dinner Recipes <span class="public-hub-count">(3)</span></h1>' in body
    assert '<meta name="robots" content="index,follow">' in body
    assert '<link rel="canonical" href="http://localhost/browse/tag/dinner">' in body
    assert '<meta property="og:image:alt" content="New Curry">' in body
    assert '<meta name="twitter:image:alt" content="New Curry">' in body
    cards = re.findall(r'<li class="public-browse-item">\s*<a href="/r/([^"]+)"', body)
    assert cards == ["new-curry", "mid-pie", "old-stew"]

    collection = _json_ld(body, "CollectionPage")
    assert collection["description"] == next(h.intro for h in TAG_HUBS if h.slug == "dinner")
    items = collection["mainEntity"]["itemListElement"]
    assert [item["url"] for item in items] == [
        "http://localhost/r/new-curry",
        "http://localhost/r/mid-pie",
        "http://localhost/r/old-stew",
    ]
    crumbs = _json_ld(body, "BreadcrumbList")["itemListElement"]
    assert [crumb["name"] for crumb in crumbs] == ["Home", "Browse", "Vegan Dinner Recipes"]


def test_hub_page_breaks_created_at_ties_by_id(app, client):
    with app.app_context():
        for suffix, slug in (
            ("001", "first-dinner"),
            ("002", "second-dinner"),
            ("003", "third-dinner"),
        ):
            _add(
                slug,
                ["dinner"],
                recipe_id=f"00000000-0000-0000-0000-000000000{suffix}",
            )

    body = client.get("/browse/tag/dinner").get_data(as_text=True)
    cards = re.findall(r'<li class="public-browse-item">\s*<a href="/r/([^"]+)"', body)
    assert cards == ["third-dinner", "second-dinner", "first-dinner"]


def test_hub_refetch_rechecks_visibility(app, client, monkeypatch):
    with app.app_context():
        leaked_id = _add("unpublished-dinner", ["dinner"], days=9)
        for index in range(2):
            _add(f"visible-dinner-{index}", ["dinner"], days=index)

        # Preserve a three-member snapshot, then simulate a concurrent
        # unpublish before the route hydrates the selected full Recipe rows.
        catalog_snapshot = public_module._catalog_tag_rows()
        leaked = db.session.get(Recipe, leaked_id)
        leaked.is_public = False
        db.session.commit()

    monkeypatch.setattr(public_module, "_catalog_tag_rows", lambda: catalog_snapshot)
    response = client.get("/browse/tag/dinner")
    body = response.get_data(as_text=True)

    assert "Unpublished Dinner" not in body
    items = _json_ld(body, "CollectionPage")["mainEntity"]["itemListElement"]
    assert all(not item["url"].endswith("/r/unpublished-dinner") for item in items)
    # KAN-389: two recipes are a hub, and the count is the recipes shown.
    assert len(items) == 2
    assert '<span class="public-hub-count">(2)</span>' in body
    assert '<meta name="robots" content="index,follow">' in body
    assert "X-Robots-Tag" not in response.headers


def test_hub_refetch_rechecks_membership(app, client, monkeypatch):
    with app.app_context():
        moved_id = _add("retagged-dinner", ["dinner"], days=9)
        for index in range(2):
            _add(f"visible-dinner-{index}", ["dinner"], days=index)

        # Preserve a three-member snapshot, then simulate a concurrent
        # retag before the route hydrates the selected full Recipe rows.
        catalog_snapshot = public_module._catalog_tag_rows()
        moved = db.session.get(Recipe, moved_id)
        moved_data = dict(moved.data or {})
        moved_data["tags"] = ["dessert"]
        moved.data = moved_data
        db.session.commit()

    monkeypatch.setattr(public_module, "_catalog_tag_rows", lambda: catalog_snapshot)
    response = client.get("/browse/tag/dinner")
    body = response.get_data(as_text=True)

    assert "Retagged Dinner" not in body
    items = _json_ld(body, "CollectionPage")["mainEntity"]["itemListElement"]
    assert all(not item["url"].endswith("/r/retagged-dinner") for item in items)
    assert len(items) == 2
    assert '<span class="public-hub-count">(2)</span>' in body
    assert '<meta name="robots" content="index,follow">' in body
    assert "X-Robots-Tag" not in response.headers


def test_tag_hubs_with_one_recipe_and_two_are_indexable_and_linked(app, client):
    """KAN-389: the threshold is one recipe, replacing three."""
    with app.app_context():
        _add("only-pancake", ["breakfast"])
        _add("only-waffle", ["brunch"])
        _add("only-cake", ["dessert"])
        for index in range(3):
            _add(f"dinner-{index}", ["dinner"], days=index)

    for path in ("/browse/tag/breakfast", "/browse/tag/dessert"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert '<meta name="robots" content="index,follow">' in response.get_data(as_text=True)
        assert "X-Robots-Tag" not in response.headers

    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    browse = client.get("/browse").get_data(as_text=True)
    for slug in ("breakfast", "dessert", "dinner"):
        assert f"<loc>http://localhost/browse/tag/{slug}</loc>" in sitemap
        assert f'href="http://localhost/browse/tag/{slug}"' in browse


def test_curated_tag_hub_with_no_recipes_is_unlinked_and_renders_no_page(app, client):
    """KAN-389: no recipe, no hub: no link, no sitemap entry, no empty page."""
    with app.app_context():
        _add("private-pancake", ["breakfast"], public=False)
        for index in range(3):
            _add(f"dinner-{index}", ["dinner"], days=index)

    response = client.get("/browse/tag/breakfast")
    assert response.status_code == 302
    assert response.headers["Location"] == "http://localhost/browse"

    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    assert "/browse/tag/breakfast" not in sitemap
    assert "<loc>http://localhost/browse/tag/dinner</loc>" in sitemap

    browse = client.get("/browse").get_data(as_text=True)
    assert "/browse/tag/breakfast" not in browse
    assert 'href="http://localhost/browse/tag/dinner"' in browse


RECIPE_HUBS_NAV = re.compile(
    r'<nav class="public-hub-links public-recipe-hubs"[^>]*>(.*?)</nav>', re.S
)


def _recipe_hub_navs(client, slug):
    body = client.get(f"/r/{slug}").get_data(as_text=True)
    return [re.findall(r'href="([^"]+)"', nav) for nav in RECIPE_HUBS_NAV.findall(body)]


def test_recipe_links_each_of_its_indexable_hubs_top_and_bottom(app, client):
    """KAN-349: a recipe in k curated hubs links those k under its title and
    again at its foot. KAN-389: a hub of one recipe counts, a tag no curated
    hub takes is not a category, and at the foot the linked tag chips are
    those links, so the hub row is not repeated beside them."""
    with app.app_context():
        _add("two-hub-recipe", ["dinner", "Tofu", "brunch", "weeknight"])
        for index in range(2):
            _add(f"dinner-{index}", ["dinner"], days=index + 1)
            _add(f"tofu-{index}", ["tofu"], days=index + 1)

    navs = _recipe_hub_navs(client, "two-hub-recipe")
    # breakfast (via "brunch") has this one recipe, which makes it a hub.
    expected = [
        "http://localhost/browse/tag/breakfast",
        "http://localhost/browse/tag/dinner",
        "http://localhost/browse/tag/tofu",
    ]
    assert navs == [expected]

    body = client.get("/r/two-hub-recipe").get_data(as_text=True)
    assert "http://localhost/browse/tag/weeknight" not in body
    (top,) = (match.start() for match in RECIPE_HUBS_NAV.finditer(body))
    foot = body.index('<section class="public-recipe-tags">')
    assert top < foot
    assert 'aria-label="Recipe categories"' in body
    chips = re.findall(r'<a class="public-tag" href="([^"]+)"', body[foot:])
    assert chips[:4] == [
        "/browse/tag/dinner",
        "/browse/tag/tofu",
        "/browse/tag/breakfast",
        "/browse/tag/weeknight",
    ]


def test_recipe_in_no_curated_hub_has_no_hub_block(app, client):
    with app.app_context():
        _add("untagged", ["weeknight"])
        _add("lonely-breakfast", ["breakfast"])

    assert _recipe_hub_navs(client, "untagged") == []
    # KAN-389: one recipe is a hub, so its own recipe links it.
    lonely = ["http://localhost/browse/tag/breakfast"]
    assert _recipe_hub_navs(client, "lonely-breakfast") == [lonely]


def test_unknown_hub_is_404(client):
    assert client.get("/browse/tag/not-a-hub").status_code == 404


def test_hub_trailing_slash_redirects(client):
    resp = client.get("/browse/tag/dinner/")
    assert resp.status_code == 301
    assert resp.headers["Location"] == "http://localhost/browse/tag/dinner"


def test_hub_trailing_slash_redirect_keeps_only_campaign_params(client):
    # ``save`` is the SPA's recipe handoff; nothing reads it on a hub URL.
    resp = client.get(
        "/browse/tag/dinner/?utm_source=email&utm_campaign=fall&save=recipe-123&next=/admin"
    )
    assert resp.status_code == 301
    assert resp.headers["Location"] == (
        "http://localhost/browse/tag/dinner?utm_source=email&utm_campaign=fall"
    )


def test_unknown_hub_trailing_slash_is_404_directly(client):
    # A 301 → 404 chain wastes crawl budget and shows up in Search Console as
    # a redirect error; an unknown slug should 404 in one hop regardless of
    # the trailing slash.
    assert client.get("/browse/tag/not-a-hub/").status_code == 404


def test_sitemap_hub_lastmod_is_newest_member(app, client):
    with app.app_context():
        for index in range(3):
            _add(f"soup-{index}", ["dinner"], days=index * 2)

    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    entry = re.search(r"<loc>http://localhost/browse/tag/dinner</loc><lastmod>([^<]+)", sitemap)
    assert entry and entry.group(1) == (BASE + timedelta(days=4)).date().isoformat()


# ── hubs in the recipe breadcrumb ────────────────────────────────────────────


def test_recipe_breadcrumb_runs_through_its_first_indexable_hub(app, client):
    with app.app_context():
        for index in range(3):
            _add(f"brunch-{index}", ["brunch", "dinner"], days=index)

    body = client.get("/r/brunch-0").get_data(as_text=True)
    crumbs = _json_ld(body, "BreadcrumbList")["itemListElement"]
    assert [(crumb["name"], crumb["item"]) for crumb in crumbs] == [
        ("Home", "http://localhost/"),
        ("Browse", "http://localhost/browse"),
        ("Vegan Breakfast Recipes", "http://localhost/browse/tag/breakfast"),
        ("Brunch 0", "http://localhost/r/brunch-0"),
    ]
    assert '<a href="http://localhost/browse/tag/breakfast">Vegan Breakfast Recipes</a>' in body


def test_public_json_carries_the_ssr_breadcrumb_trail(app, client):
    """KAN-295: the SPA's visible breadcrumb reads the same trail as the SSR page."""
    with app.app_context():
        for index in range(3):
            _add(f"brunch-{index}", ["brunch", "dinner"], days=index)
        _add("lonely-pancake-json", ["unhubbed"])

    ssr = _json_ld(client.get("/r/brunch-0").get_data(as_text=True), "BreadcrumbList")
    api = client.get("/api/recipes/public/brunch-0").get_json()["breadcrumbs"]
    assert [(c["name"], c["url"]) for c in api] == [
        (c["name"], c["item"]) for c in ssr["itemListElement"]
    ]
    assert api[2]["name"] == "Vegan Breakfast Recipes"

    thin = client.get("/api/recipes/public/lonely-pancake-json").get_json()["breadcrumbs"]
    assert [c["name"] for c in thin] == ["Home", "Browse", "Lonely Pancake Json"]


def test_recipe_breadcrumb_runs_through_a_one_recipe_hub(app, client):
    """KAN-389: a curated hub exists from its first recipe, so the trail uses it.
    A tag that only has a derived hub is not a breadcrumb category."""
    with app.app_context():
        _add("lonely-pancake", ["breakfast"])
        _add("lonely-seitan", ["seitan"])

    body = client.get("/r/lonely-pancake").get_data(as_text=True)
    names = [c["name"] for c in _json_ld(body, "BreadcrumbList")["itemListElement"]]
    assert names == ["Home", "Browse", "Vegan Breakfast Recipes", "Lonely Pancake"]

    body = client.get("/r/lonely-seitan").get_data(as_text=True)
    names = [c["name"] for c in _json_ld(body, "BreadcrumbList")["itemListElement"]]
    assert names == ["Home", "Browse", "Lonely Seitan"]
