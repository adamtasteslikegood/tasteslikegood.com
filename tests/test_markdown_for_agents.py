"""Tests for Markdown for agents on the public pages (KAN-397).

Covers:
- ``Accept: text/markdown`` on /r/<slug> and /browse returns Markdown
- the same URLs still return HTML to a browser
- both representations say ``Vary: Accept``
- a 404 and a redirect are passed on as they are
- other paths are not touched, and the switch turns it all off
- a recipe name in an image's alt text stays text in the Markdown
"""

import json
import re
import sys
import uuid
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from flask import Response  # noqa: E402

from utils import markdown_for_agents  # noqa: E402
from utils.markdown_for_agents import (  # noqa: E402
    _is_public_page,
    _with_vary_accept,
    escape_attributes_for_markdown,
)

MARKDOWN = {"Accept": "text/markdown"}


def _build_app(monkeypatch, **overrides):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    return create_app(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        WTF_CSRF_ENABLED=False,
        **overrides,
    )


@pytest.fixture
def app(monkeypatch):
    app = _build_app(monkeypatch)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def _add_recipe(app, name="Thai Peanut Noodles", slug="thai-peanut-noodles", **extra):
    with app.app_context():
        db.session.add(
            Recipe(
                id=str(uuid.uuid4()),
                user_id=None,
                name=name,
                slug=slug,
                is_public=True,
                data={
                    "name": name,
                    "description": f"{name} description",
                    "ingredients": {
                        "Main": [{"name": "rice noodles", "amount": [200], "units": "g"}]
                    },
                    "instructions": ["Boil the noodles."],
                    **extra,
                },
            )
        )
        db.session.commit()


def _vary(response):
    return [
        token.strip().lower()
        for value in response.headers.getlist("Vary")
        for token in value.split(",")
    ]


def test_recipe_page_is_markdown_when_asked(app, client):
    _add_recipe(app)

    response = client.get("/r/thai-peanut-noodles", headers=MARKDOWN)

    assert response.status_code == 200
    assert response.mimetype == "text/markdown"
    body = response.get_data(as_text=True)
    assert "# Thai Peanut Noodles" in body
    assert "rice noodles" in body
    assert "Boil the noodles." in body
    assert "<html" not in body
    assert "accept" in _vary(response)
    assert response.content_length == len(response.get_data())


def test_markdown_is_the_page_content_without_the_page_furniture(app, client):
    _add_recipe(app)

    recipe = client.get("/r/thai-peanut-noodles", headers=MARKDOWN).get_data(as_text=True)
    browse = client.get("/browse", headers=MARKDOWN).get_data(as_text=True)

    # One title, the steps numbered once, no breadcrumb, header or footer.
    assert recipe.count("# Thai Peanut Noodles") == 1
    assert "1. Boil the noodles." in recipe
    assert "1. 1." not in recipe
    assert "[Home]" not in recipe
    assert "Privacy" not in recipe
    # The browse page keeps its recipe links but not its form or label.
    assert "(/r/thai-peanut-noodles)" in browse
    assert "Newest first" not in browse
    assert "Anti-recipe browse" not in browse


def test_recipe_page_is_still_html_for_a_browser(app, client):
    _add_recipe(app)

    response = client.get("/r/thai-peanut-noodles", headers={"Accept": "text/html"})

    assert response.status_code == 200
    assert response.mimetype == "text/html"
    assert "<html" in response.get_data(as_text=True)
    assert "accept" in _vary(response)


def test_browse_is_markdown_when_asked(app, client):
    _add_recipe(app)

    response = client.get("/browse", headers=MARKDOWN)

    assert response.status_code == 200
    assert response.mimetype == "text/markdown"
    assert "(/r/thai-peanut-noodles)" in response.get_data(as_text=True)
    assert "accept" in _vary(response)


@pytest.mark.parametrize("path", ["/r/bracket-soup", "/browse", "/browse/tag/dinner"])
def test_recipe_name_in_image_alt_stays_text(app, client, path):
    name = "Soup](https://example.invalid) [more"
    _add_recipe(
        app,
        name=name,
        slug="bracket-soup",
        tags=["dinner"],
        stock_image_url="https://images.example.test/soup.jpg",
    )

    markdown = client.get(path, headers=MARKDOWN).get_data(as_text=True)
    html = client.get(path, headers={"Accept": "text/html"}).get_data(as_text=True)

    assert (
        r"![Soup\](https://example.invalid) \[more](https://images.example.test/soup.jpg"
        in markdown
    )
    assert not re.search(r"(?<!\\)\]\(https://example\.invalid", markdown)
    assert 'alt="Soup](https://example.invalid) [more"' in html


def test_recipe_name_in_link_title_keeps_its_quotes_escaped(app, client):
    _add_recipe(app)
    _add_recipe(app, name='Stew\\" [x](https://example.invalid) "', slug="quote-stew")

    markdown = client.get("/r/thai-peanut-noodles", headers=MARKDOWN).get_data(as_text=True)

    assert '(/r/quote-stew "Stew\\\\\\" [x](https://example.invalid) \\"")' in markdown


def _escaped_by_hook(app, body, content_type):
    with app.test_request_context("/r/x", headers=MARKDOWN):
        response = Response(body, content_type=content_type)
        return escape_attributes_for_markdown(response).get_data()


def test_hook_escapes_a_page_it_cannot_re_encode_as_is(app):
    page = b'<main><img alt="&#233;](https://example.invalid) [x" src="/a.png"></main>'

    body = _escaped_by_hook(app, page, "text/html; charset=us-ascii")

    assert body == b'<main><img alt="&#233;\\](https://example.invalid) \\[x" src="/a.png"/></main>'


def test_hook_escapes_a_page_that_grows_past_the_limit(app, monkeypatch):
    page = b'<main><img alt="Soup](https://example.invalid) [x" src="/a.png"></main>'
    monkeypatch.setattr(markdown_for_agents, "MAX_HTML_BYTES", len(page))

    body = _escaped_by_hook(app, page, "text/html; charset=utf-8")

    assert len(body) > len(page)
    assert rb"Soup\](https://example.invalid) \[x" in body


def test_markdown_follows_the_page_with_no_cache(app, client):
    _add_recipe(app)
    assert client.get("/r/thai-peanut-noodles", headers=MARKDOWN).status_code == 200

    with app.app_context():
        Recipe.query.filter_by(slug="thai-peanut-noodles").update({"is_public": False})
        db.session.commit()

    assert client.get("/r/thai-peanut-noodles", headers=MARKDOWN).status_code == 404


def test_missing_recipe_stays_a_404(client):
    response = client.get("/r/no-such-recipe", headers=MARKDOWN)

    assert response.status_code == 404
    assert response.mimetype != "text/markdown"
    assert "accept" in _vary(response)


def test_trailing_slash_redirect_is_passed_on(client):
    response = client.get("/r/thai-peanut-noodles/", headers=MARKDOWN)

    assert response.status_code == 301
    assert response.headers["Location"].endswith("/r/thai-peanut-noodles")


def test_other_paths_are_not_touched(app, client):
    _add_recipe(app)

    response = client.get("/api/recipes/public/thai-peanut-noodles", headers=MARKDOWN)

    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert "accept" not in _vary(response)


def test_post_is_not_converted(client):
    response = client.post("/browse", headers=MARKDOWN)

    assert response.status_code == 405
    assert response.mimetype != "text/markdown"


def test_switch_off_serves_html_only(monkeypatch):
    app = _build_app(monkeypatch, MARKDOWN_FOR_AGENTS=False)
    with app.app_context():
        db.create_all()
        _add_recipe(app)

        response = app.test_client().get("/r/thai-peanut-noodles", headers=MARKDOWN)

        assert response.status_code == 200
        assert response.mimetype == "text/html"
        assert "accept" not in _vary(response)
        db.session.remove()
        db.drop_all()


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/r/some-recipe", True),
        ("/browse", True),
        ("/browse/tag/dinner", True),
        ("/", False),
        ("/browsers", False),
        ("/recipe/file.json", False),
        ("/api/recipes/public/some-recipe", False),
        ("/sitemap.xml", False),
    ],
)
def test_public_page_paths(path, expected):
    assert _is_public_page(path) is expected


@pytest.mark.parametrize(
    "headers, expected",
    [
        ([], [("Vary", "Accept")]),
        ([("Vary", "Cookie")], [("Vary", "Cookie"), ("Vary", "Accept")]),
        ([("Vary", "Cookie, Accept")], [("Vary", "Cookie, Accept")]),
        ([("vary", "*")], [("vary", "*")]),
    ],
)
def test_vary_accept_is_added_once(headers, expected):
    assert _with_vary_accept(headers) == expected


@pytest.fixture
def card_catalog(app, monkeypatch):
    monkeypatch.setattr("blueprints.public_bp.BROWSE_PAGE_SIZE", 2)
    for n in range(1, 10):
        name = "Rice & Beans [One]" if n == 1 else f"Rice & Beans {n}"
        data = {"name": name, "description": "Serve warm.", "prepTime": 5, "tags": ["dinner"]}
        if n % 2 == 0:
            data["ai_image_data"] = "aW1hZ2U="
        db.session.add(
            Recipe(
                id=str(uuid.UUID(int=n)),
                name=name,
                slug=f"beans-{n}",
                is_public=n != 9,
                data=data,
            )
        )
    db.session.commit()


def _render_markdown(response):
    assert response.status_code == 200
    assert response.mimetype == "text/markdown"
    return BeautifulSoup(
        MarkdownIt("commonmark").render(response.get_data(as_text=True)), "html.parser"
    )


@pytest.mark.parametrize(
    "path, count",
    [("/browse", 2), ("/browse?page=4", 2), ("/browse/tag/dinner", 8), ("/r/beans-1", 6)],
)
def test_markdown_card_titles_match_html_destinations(client, card_catalog, path, count):
    html = BeautifulSoup(client.get(path, headers={"Accept": "text/html"}).data, "html.parser")
    markdown = _render_markdown(client.get(path, headers=MARKDOWN))
    cards = html.select(".public-browse-item > a")
    assert len(cards) == count
    expected = [(a.select_one("h2, h3").get_text(), a["href"]) for a in cards]
    links = markdown.select('h2 > a[href^="/r/"], h3 > a[href^="/r/"]')
    assert [(a.get_text(), a["href"]) for a in links] == expected
    assert "beans-9" not in str(markdown)
    if path.startswith("/browse"):
        assert "Serve warm." in markdown.get_text()
        assert not markdown.select('a[href^="/api/"]')
        assert [img["src"] for img in markdown.select("img")] == [
            img["src"] for img in html.select(".public-browse-item img")
        ]
        assert [a["href"] for a in markdown.select('a[href^="/browse"]')] == [
            a["href"]
            for a in html.select("main .public-page-compact a, main .public-browse-pagination a")
        ]
    for title, href in expected:
        destination = _render_markdown(client.get(href, headers=MARKDOWN))
        assert destination.h1.get_text() == title
    assert client.get("/r/beans-9", headers=MARKDOWN).status_code == 404


def test_card_links_follow_markdown_negotiation(client, card_catalog):
    plain = client.get("/browse")
    for accept in ("*/*", "text/html, text/markdown;q=0"):
        response = client.get("/browse", headers={"Accept": accept})
        assert response.mimetype == "text/html"
        assert response.data == plain.data
    mixed = client.get("/browse", headers={"Accept": "text/html, text/markdown;q=0.7"})
    assert len(_render_markdown(mixed).select('h2 > a[href^="/r/"]')) == 2


def _frontmatter(response):
    text = response.get_data(as_text=True)
    assert text.startswith("---\n")
    head, body = text[4:].split("\n---\n\n", 1)
    assert body.strip()
    fields = dict(line.split(": ", 1) for line in head.splitlines())
    return {key: json.loads(value) for key, value in fields.items()}


@pytest.mark.parametrize(
    "path",
    [
        "/browse",
        "/browse?page=4",
        "/browse?sort=name",
        "/browse/tag/dinner",
        "/r/beans-1",
        "/r/beans-2",
    ],
)
def test_markdown_frontmatter_matches_the_public_page(client, card_catalog, path):
    html = client.get(path, headers={"Accept": "text/html"})
    markdown = client.get(path, headers=MARKDOWN)
    for response in (html, markdown):
        assert response.status_code == 200
        assert _vary(response).count("accept") == 1
        assert response.content_length == len(response.data)
    assert html.mimetype == "text/html"
    assert html.data.startswith(b"<!doctype html>")
    assert markdown.mimetype == "text/markdown"
    page = BeautifulSoup(html.get_data(as_text=True), "html.parser")
    expected = {
        "url": page.select_one('link[rel="canonical"]')["href"],
        "title": page.select_one('meta[property="og:title"]')["content"],
        "description": page.select_one('meta[name="description"]')["content"],
    }
    if image := page.select_one('meta[property="og:image"]'):
        expected["image"] = image["content"]
    assert _frontmatter(markdown) == expected


def test_recipe_metadata_stays_text_for_readers_without_yaml_support(app, client):
    name = "[Rice](https://example.invalid/link) ![Beans](https://example.invalid/image)"
    _add_recipe(app, name=name, slug="rice-beans")
    response = client.get("/r/rice-beans", headers=MARKDOWN)
    rendered = _render_markdown(response)
    assert not rendered.select(
        '[href^="https://example.invalid"], [src^="https://example.invalid"]'
    )
    assert rendered.h1.get_text() == name
    assert name in _frontmatter(response)["title"]
    assert response.content_length == len(response.data)


@pytest.mark.parametrize("media", ["text/html", "text/markdown"])
def test_public_page_preserves_policy_and_vary_on_every_request(app, client, media):
    @app.after_request
    def set_policy(response):
        response.headers["Content-Signal"] = "search=yes, ai-input=no, ai-train=no"
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Cache-Tag"] = "browse"
        response.vary.add("Cookie")
        return response

    for _ in range(2):
        response = client.get("/browse", headers={"Accept": media})
        assert response.mimetype == media
        assert response.headers.getlist("Content-Signal") == [
            "search=yes, ai-input=no, ai-train=no"
        ]
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.headers["Cache-Tag"] == "browse"
        assert "cookie" in _vary(response)
        assert _vary(response).count("accept") == 1
