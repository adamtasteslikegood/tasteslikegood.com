"""Markdown for agents (KAN-397).

A GET for a public page that sends ``Accept: text/markdown`` gets the page as
Markdown. Everything else gets the HTML it always did. The negotiation and the
conversion are md4a's WSGI middleware. Public pages use inline recipe links
for conversion, and quoted metadata stays text even in Markdown-only readers.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable

from bs4 import BeautifulSoup
from flask import Response, request
from md4a._negotiation import accepts_markdown, declared_charset
from md4a.wsgi import MarkdownForAgentsWSGIMiddleware
from werkzeug.wrappers import Response as WSGIResponse

StartResponse = Callable[..., Any]
WSGIApp = Callable[[dict[str, Any], StartResponse], Iterable[bytes]]
_FRONTMATTER_ESCAPES = str.maketrans({c: f"\\u{ord(c):04x}" for c in "[]<>`"})


def _protect_frontmatter(response: WSGIResponse) -> None:
    """Use YAML string escapes for Markdown syntax in md4a's double-quoted metadata."""
    if response.mimetype != "text/markdown":
        return
    head, boundary, body = response.get_data(as_text=True).partition("\n---\n")
    if boundary and head.startswith("---\n"):
        escaped = head.translate(_FRONTMATTER_ESCAPES)
        if escaped != head:
            response.set_data(escaped + boundary + body)


# md4a's own limit; it hands a larger page back unconverted.
MAX_HTML_BYTES = 5_000_000

_ALT_SPECIALS = re.compile(r"([\\\[\]`*_<>&!|])")


def _is_public_page(path: str) -> bool:
    """The server-rendered public pages: a recipe, the browse index, a hub."""
    return path.startswith("/r/") or path == "/browse" or path.startswith("/browse/")


def _with_vary_accept(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The headers, with ``Accept`` among the ``Vary`` values."""
    tokens = [
        token.strip().lower()
        for name, value in headers
        if name.lower() == "vary"
        for token in value.split(",")
    ]
    if "accept" in tokens or "*" in tokens:
        return headers
    return [*headers, ("Vary", "Accept")]


def escape_attributes(html: str) -> str:
    """The page, with ``alt`` and ``title`` values made safe to convert.

    md4a's ``escape_misc`` escapes page text but copies these attributes into
    the Markdown as they are, and the templates put user-written recipe names
    in them. Each value goes on one line, with the characters that could end
    the image or link around it escaped.
    """
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("[alt]"):
        tag["alt"] = _ALT_SPECIALS.sub(r"\\\1", " ".join(str(tag["alt"]).split()))
    for tag in soup.select("[title]"):
        tag["title"] = " ".join(str(tag["title"]).split()).replace("\\", "\\\\")
    return str(soup)


def escape_attributes_for_markdown(response: Response) -> Response:
    """``after_request``: run ``escape_attributes`` on a page md4a will convert.

    Only a successful, fully rendered HTML response to a Markdown request for
    a public page is touched; a browser's HTML, redirects, errors and streamed
    or oversized bodies go out exactly as rendered.
    """
    if (
        request.method != "GET"
        or not _is_public_page(request.path)
        or not accepts_markdown(", ".join(request.headers.getlist("Accept")))
        or not 200 <= response.status_code < 300
        or response.status_code == 206
        or response.mimetype != "text/html"
        or response.is_streamed
        or response.headers.get("Content-Encoding", "identity").lower() != "identity"
        or response.headers.get("Content-Range")
    ):
        return response
    body = response.get_data()
    if len(body) > MAX_HTML_BYTES:
        return response
    charset = declared_charset(response.headers.get("Content-Type", ""))
    try:
        html = body.decode(charset)
    except (LookupError, UnicodeError):
        # md4a cannot decode it either, so it passes the page on unconverted.
        return response
    # Always the escaped page from here: should escaping push it past md4a's
    # limit, md4a sends this HTML on unconverted rather than the original.
    response.set_data(escape_attributes(html).encode(charset, "xmlcharrefreplace"))
    return response


class PublicPagesMarkdown:
    """Offer the public pages as Markdown; pass every other request straight on.

    Nothing is cached: each Markdown response is converted from the HTML the
    application has just rendered, so it is as fresh as the page, it carries
    that response's own headers, and no memory is held between requests.
    """

    def __init__(self, app: WSGIApp) -> None:
        self.app = app
        self.markdown = MarkdownForAgentsWSGIMiddleware(
            app,
            cache_responses=False,
            max_html_bytes=MAX_HTML_BYTES,
            # Convert the page content, not the site header and footer around
            # it. Inside it, drop what only a browser needs: the breadcrumb and
            # the browse page's label (the eyebrow), the sort and tag form, and
            # the template's step numbers, which the Markdown list repeats.
            content_selector="main",
            strip_selectors=(
                ".public-eyebrow",
                ".public-browse-filter",
                ".public-step-number",
                '.public-feedback-rows .public-feedback-stars [aria-hidden="true"]',
            ),
            # KAN-356 (R16): cooks' feedback notes are user-written text. Escape
            # stray Markdown across the page, and render each note (marked
            # ``data-md="plain"`` in the template) as literal text, so a note
            # can never become a live link, image or heading for an agent.
            escape_misc=True,
            literal_selectors=('[data-md="plain"]',),
            frontmatter="extended",
        )

    def __call__(self, environ: dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
        if not _is_public_page(environ.get("PATH_INFO", "")):
            return self.app(environ, start_response)

        environ["tlg.markdown"] = environ.get("REQUEST_METHOD") == "GET" and accepts_markdown(
            environ.get("HTTP_ACCEPT", "")
        )

        # The same URL now has two representations, so a cache must key on
        # Accept for the HTML one too, not only for the Markdown one.
        def start_varying(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
            if exc_info is not None:
                return start_response(status, _with_vary_accept(headers), exc_info)
            return start_response(status, _with_vary_accept(headers))

        if not environ["tlg.markdown"]:
            return self.markdown(environ, start_varying)

        response = WSGIResponse.from_app(self.markdown, environ)
        _protect_frontmatter(response)
        return response(environ, start_varying)
