"""
Public SSR tag-hub aggregation, related/adjacent internal linking, breadcrumb
trails, and browse/hub pagination helpers (KAN-461).

Extracted from ``blueprints.public_bp`` to keep catalog tag scans, curated hub
membership, and browse query/pagination mechanics in a cohesive service module.
"""

import logging
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime
from math import ceil
from typing import Any, TypeVar, cast

from flask import abort, current_app, has_app_context, redirect, request, url_for
from flask.typing import ResponseReturnValue
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import Recipe
from services.public_seo import _canonical_url, _public_base_url, _recipe_tags
from services.recipe_metadata import MAX_DESCRIPTION_LENGTH
from services.tag_hubs import (
    HUBS_BY_SLUG,
    MIN_INDEXABLE_RECIPES,
    TAG_HUBS,
    TagHub,
    generic_hub,
    hub_slug_for_tag,
    hubs_for_tags,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _bp_attr(name: str, default: _T) -> _T:
    """Resolve ``name`` from ``blueprints.public_bp`` when loaded so test monkeypatches apply."""
    bp_mod = sys.modules.get("blueprints.public_bp")
    return cast(_T, getattr(bp_mod, name, default)) if bp_mod is not None else default


BROWSE_PAGE_SIZE = 20
# KAN-296: hubs page at the same size as /browse, so a hub's cards and the
# browse index read as one paginated surface.
HUB_PAGE_SIZE = BROWSE_PAGE_SIZE
# Numbered anchors shown either side of the current page; the first and last
# page are always shown, and a longer run collapses to an ellipsis.
PAGINATION_WINDOW = 2
# ``?page=`` in its one canonical spelling: a positive integer, no sign, no
# leading zero, no whitespace. Nine digits bounds the int() conversion; a page
# that large is past the last page anyway, so it 404s like any other.
_PAGE_PARAM = re.compile(r"[1-9][0-9]{0,8}")
# KAN-298: the ``/browse?sort=`` orderings. ``newest`` is the default listing.
BROWSE_SORT_LABELS = {"newest": "Newest first", "oldest": "Oldest first", "name": "Name A to Z"}
BROWSE_SORTS = tuple(BROWSE_SORT_LABELS)
# A recipe tag is a short label; anything longer in ``?tag=`` is cut here.
MAX_TAG_FILTER_LENGTH = 60

RELATED_RECIPE_COUNT = 6
# KAN-389 (ENG-DEC-6): every public page reads the catalog scan, and since
# every tag is a hub it is grouped by tag as well, so a process keeps one scan
# this long. A recipe write committed in the process drops it at once; another
# process sees the write when its own copy expires.
CATALOG_CACHE_SECONDS = 60
_CATALOG_CACHE_KEY = "public_catalog_tag_rows"
_CATALOG_STALE = "public_catalog_stale"


def _catalog_tag_rows() -> list[Any]:
    """``(id, created_at, updated_at, tags)`` for every public recipe.

    The one catalog scan the related-recipes block and the tag hubs share. It
    reads ``data -> 'tags'`` only — never the full ``data`` blob, which can still
    carry legacy base64 images.

    The rows may be up to ``CATALOG_CACHE_SECONDS`` old. Nothing is rendered
    from them alone: every block loads its recipes again with the public
    predicates, and a hub the rows do not know is looked up afresh (``_hub_rows``).
    """
    cache = _catalog_cache()
    kept = cache["kept"]
    if kept is not None and time.monotonic() < kept[0]:
        kept_rows: list[Any] = kept[1]
        return kept_rows
    writes = cache["writes"]
    rows: list[Any] = (
        Recipe.query.with_entities(
            Recipe.id,
            Recipe.created_at,
            Recipe.updated_at,
            Recipe.data["tags"].label("tags"),
        )
        .filter(Recipe.is_public.is_(True), Recipe.slug.isnot(None))
        .all()
    )
    if cache["writes"] == writes:
        # No recipe write was committed while the scan ran, so it is current.
        cache["kept"] = (time.monotonic() + CATALOG_CACHE_SECONDS, rows)
    return rows


def _catalog_cache() -> dict[str, Any]:
    """This app's kept scan, ``(expires, rows)`` or None, and its count of recipe writes."""
    cache: dict[str, Any] = current_app.extensions.setdefault(
        _CATALOG_CACHE_KEY, {"kept": None, "writes": 0}
    )
    return cache


def _drop_catalog_cache() -> None:
    """Forget the kept catalog scan, so the next read is a fresh one."""
    if has_app_context():
        cache = _catalog_cache()
        cache["writes"] += 1
        cache["kept"] = None


@event.listens_for(db.session, "after_flush")
def _note_recipe_write(session: Any, _flush_context: Any) -> None:
    # Publish, unpublish, delete and tag edits all write a Recipe row.
    if any(isinstance(row, Recipe) for row in (*session.new, *session.dirty, *session.deleted)):
        session.info[_CATALOG_STALE] = True


@event.listens_for(db.session, "after_commit")
def _drop_catalog_cache_on_recipe_commit(session: Any) -> None:
    if session.info.pop(_CATALOG_STALE, False):
        _drop_catalog_cache()


def _row_tags(row: Any) -> list[Any]:
    return row.tags if isinstance(row.tags, list) else []


def _related_recipes(recipe: Recipe, catalog: list[Any]) -> list[Recipe]:
    """Public recipes that share the most tags with ``recipe``, newest first on ties.

    Recipe pages linked to no other recipe, so link equity stopped at every page
    (SEO audit O2). Scoring uses the lightweight catalog rows, then loads the
    chosen few in full for their cards.
    """
    own_tags = {tag.lower() for tag in _recipe_tags(recipe.data or {})}
    rows = [row for row in catalog if row.id != recipe.id]

    def rank(row: Any) -> tuple[int, datetime]:
        tags = _row_tags(row)
        shared = own_tags & {tag.strip().lower() for tag in tags if isinstance(tag, str)}
        return len(shared), row.created_at or datetime.min

    chosen = [row.id for row in sorted(rows, key=rank, reverse=True)[:RELATED_RECIPE_COUNT]]
    if not chosen:
        return []
    # Mirror the filters from the scoring query: under READ COMMITTED, a recipe
    # unpublished (or slug-nulled) between the two queries would otherwise be
    # linked from a public page and 404 on click.
    by_id = {
        related.id: related
        for related in Recipe.query.filter(
            Recipe.id.in_(chosen), Recipe.is_public.is_(True), Recipe.slug.isnot(None)
        ).all()
    }
    return [by_id[recipe_id] for recipe_id in chosen if recipe_id in by_id]


def _adjacent_recipes(recipe: Recipe, catalog: list[Any]) -> dict[str, Any] | None:
    """The recipes listed directly before and after this one on ``/browse`` (KAN-342).

    Default browse order: newest first, ``id`` breaking ties. ``previous`` is
    the newer neighbour and ``next`` the older one; either is ``None`` at an
    end of the list. Returns ``None`` when there is no neighbour at all.
    """
    ordered = sorted(
        catalog, key=lambda row: (row.created_at or datetime.min, row.id), reverse=True
    )
    index = next((i for i, row in enumerate(ordered) if row.id == recipe.id), None)
    if index is None:
        return None
    wanted = {
        "previous": ordered[index - 1].id if index > 0 else None,
        "next": ordered[index + 1].id if index + 1 < len(ordered) else None,
    }
    ids = [value for value in wanted.values() if value]
    if not ids:
        return None
    found = {
        row.id: {"name": row.name, "url": url_for("public.show_public_recipe", slug=row.slug)}
        for row in Recipe.query.with_entities(Recipe.id, Recipe.name, Recipe.slug).filter(
            Recipe.id.in_(ids), Recipe.is_public.is_(True), Recipe.slug.isnot(None)
        )
    }
    if not found:
        # Both neighbours stopped being public between the two queries.
        return None
    return {side: found.get(value) for side, value in wanted.items()}


def _hub_members(catalog: list[Any]) -> dict[str, list[Any]]:
    """Map each hub slug to its catalog rows in one catalog pass.

    Every curated hub has an entry, with or without recipes. KAN-389: so does
    every other tag at least one row carries, under ``hub_slug_for_tag``.
    """
    members: dict[str, list[Any]] = {hub.slug: [] for hub in TAG_HUBS}
    for row in catalog:
        for slug in {hub_slug_for_tag(tag) for tag in _row_tags(row)}:
            if slug:
                members.setdefault(slug, []).append(row)
    return members


def _hub_rows(slug: str, *, fresh: bool = False) -> list[Any]:
    """Catalog rows of the hub at ``slug``; empty when no public recipe carries the tag.

    A kept catalog scan can predate the publish that created the hub, so a
    miss on one is checked against a fresh scan before the hub is reported
    missing: a recipe's tag links work from the moment it is published.
    ``fresh`` reads a new scan outright.
    """
    if not slug:
        return []
    if fresh:
        _drop_catalog_cache()
    catalog_fn = _bp_attr("_catalog_tag_rows", _catalog_tag_rows)
    kept = _catalog_cache()["kept"]
    rows = _hub_members(catalog_fn()).get(slug)
    if not rows and kept is not None and _catalog_cache()["kept"] is kept:
        # The answer came from the kept scan, not from one made just now.
        _drop_catalog_cache()
        rows = _hub_members(catalog_fn()).get(slug)
    return rows or []


def _no_hub_response(slug: str) -> ResponseReturnValue:
    """What a hub URL answers when no public recipe carries its tag (KAN-389).

    Such a tag has no hub, and an empty page is never rendered. A curated hub
    keeps permanent links (the app's footer lists all of them) and returns with
    its next recipe, so it sends the visitor on to ``/browse`` for now. Any
    other slug is a 404, whose page links to ``/browse``.
    """
    if slug in HUBS_BY_SLUG:
        canonical_fn = _bp_attr("_canonical_url", _canonical_url)
        return redirect(canonical_fn("public.browse_public_recipes"), code=302)
    abort(404)


def _hub_for(slug: str, rows: list[Any]) -> TagHub:
    """The hub at ``slug``: the curated one, else derived from its ``rows``' tags."""
    return HUBS_BY_SLUG.get(slug) or generic_hub(
        slug,
        [tag for row in rows for tag in _row_tags(row) if hub_slug_for_tag(tag) == slug],
    )


def _counts_from_members(members: dict[str, list[Any]]) -> dict[str, int]:
    return {slug: len(rows) for slug, rows in members.items()}


def _hub_counts(catalog: list[Any]) -> dict[str, int]:
    return _counts_from_members(_hub_members(catalog))


def _hub_indexable(total: int) -> bool:
    """Whether a hub of ``total`` recipes is indexed: ``MIN_INDEXABLE_RECIPES`` decides."""
    return total >= MIN_INDEXABLE_RECIPES


def _linkable_hubs(counts: dict[str, int]) -> list[TagHub]:
    """Curated hubs big enough to index, listed as the site's categories (KAN-274).

    The footer, the ``/browse`` category row, a recipe's breadcrumb and its
    hub links name these. A tag's own hub is reached from the tag's chip.
    """
    return [hub for hub in TAG_HUBS if _hub_indexable(counts[hub.slug])]


def _footer_hubs() -> list[dict[str, str]]:
    """Hub links for the site footer of every page on ``base_public.html`` (KAN-319).

    The same rule as every other category link: a hub that is not indexable
    gets none. Paths are literal, like the rest of the footer set. The error
    pages extend the base template too, so a failed catalog read (the 500 page
    after a database error) yields no hub links rather than a second failure.
    """
    catalog_fn = _bp_attr("_catalog_tag_rows", _catalog_tag_rows)
    try:
        linkable = _linkable_hubs(_hub_counts(catalog_fn()))
    except SQLAlchemyError:
        logger.warning("footer hub links skipped: catalog read failed", exc_info=True)
        return []
    return [{"href": f"/browse/tag/{hub.slug}", "label": hub.label} for hub in linkable]


def _hub_slug_url(slug: str) -> str:
    canonical_fn = _bp_attr("_canonical_url", _canonical_url)
    url: str = canonical_fn("public.show_tag_hub", hub_slug=slug)
    return url


def _hub_url(hub: TagHub) -> str:
    return _hub_slug_url(hub.slug)


def _tag_links(tags: Any, limit: int | None = None) -> list[dict[str, str]]:
    """A published recipe's tag chips, each a link to the tag's hub (KAN-389).

    The recipe showing the chip is public and carries the tag, so the hub has
    at least that recipe. A tag with no slug (no letter or digit) has no hub
    and links to the ``/browse?tag=`` view of the same recipes instead.
    """
    links = []
    for tag in _recipe_tags({"tags": tags})[:limit]:
        slug = hub_slug_for_tag(tag)
        links.append(
            {
                "label": tag,
                "url": (
                    url_for("public.show_tag_hub", hub_slug=slug)
                    if slug
                    else url_for("public.browse_public_recipes", tag=tag)
                ),
            }
        )
    return links


def _hub_description(hub: TagHub, total: int, recipes: list[Recipe]) -> str:
    """Meta description text of a hub page: the curated intro, else derived (KAN-389).

    A derived one counts the hub's recipes and names the first of this page,
    so no two hubs share it, and is built from whole sentences that fit a
    result snippet rather than being cut mid-word.
    """
    if hub.intro:
        return hub.intro
    lead = f"{total} vegan {'recipe' if total == 1 else 'recipes'} tagged “{hub.label}”"
    names = [recipe.name for recipe in recipes[:3]]
    candidates = []
    for shown in range(len(names), 0, -1):
        listed = " and ".join(filter(None, [", ".join(names[: shown - 1]), names[shown - 1]]))
        candidates.append(f"{lead}{':' if shown == total else ', including'} {listed}.")
    candidates.append(f"{lead}.")
    text = next((c for c in candidates if len(c) <= MAX_DESCRIPTION_LENGTH), candidates[-1])
    closing = f"{text} Measured ingredients and a step-by-step method."
    return closing if len(closing) <= MAX_DESCRIPTION_LENGTH else text


def _breadcrumbs(recipe: Recipe | None = None, hub: TagHub | None = None) -> list[dict[str, str]]:
    """Home → Browse [→ hub] [→ recipe]: the visible trail and its BreadcrumbList."""
    base_url_fn = _bp_attr("_public_base_url", _public_base_url)
    canonical_fn = _bp_attr("_canonical_url", _canonical_url)
    crumbs = [
        {"name": "Home", "url": f"{base_url_fn()}/"},
        {"name": "Browse", "url": canonical_fn("public.browse_public_recipes")},
    ]
    if hub is not None:
        crumbs.append({"name": hub.title, "url": _hub_url(hub)})
    if recipe is not None:
        crumbs.append(
            {
                "name": recipe.name,
                "url": canonical_fn("public.show_public_recipe", slug=recipe.slug),
            }
        )
    return crumbs


def _recipe_breadcrumbs(
    recipe: Recipe, tags: list[str], catalog: list[Any]
) -> list[dict[str, str]]:
    """A published recipe's trail. KAN-274: it runs through the first indexable hub.

    Shared by the SSR page and the public JSON payload, so the SPA's visible
    breadcrumb (KAN-295) is the same trail as the page's BreadcrumbList.
    """
    linkable = {hub.slug for hub in _linkable_hubs(_hub_counts(catalog))}
    category = next((hub for hub in hubs_for_tags(tags) if hub.slug in linkable), None)
    return _breadcrumbs(recipe, category)


def _recipe_hubs(tags: list[str], catalog: list[Any]) -> list[dict[str, str]]:
    """Every indexable hub a recipe belongs to, for its hub links (KAN-349).

    The breadcrumb names only the first; the page links them all, at the top
    and at the bottom, so each recipe page is a way into each of its hubs.
    """
    linkable = {hub.slug for hub in _linkable_hubs(_hub_counts(catalog))}
    return [
        {"title": hub.title, "url": _hub_url(hub)}
        for hub in hubs_for_tags(tags)
        if hub.slug in linkable
    ]


def _carried_redirect_params(*, keep_save: bool) -> dict[str, str]:
    """Query params a trailing-slash 301 may carry: ``utm_*`` and, optionally, ``save``.

    Only allow-listed keys, rebuilt by ``url_for`` onto the canonical host, never
    the raw query string (CodeQL py/url-redirection). ``save`` is the SPA's
    save-to-cookbook handoff and only means something on a recipe URL.
    """
    return {
        key: value
        for key, value in request.args.items()
        if (keep_save and key == "save")
        or (key.startswith("utm_") and key.replace("_", "").isalnum())
    }


def _requested_page() -> int | None:
    """The ``?page=`` number: 1 when absent, ``None`` when not a canonical page (KAN-296).

    Only the ``page`` key is read; any other query parameter is left alone. A
    repeated key (``?page=2&page=3``) is not a canonical spelling either.
    """
    values = request.args.getlist("page")
    if not values:
        return 1
    if len(values) > 1:
        return None
    raw = values[0]
    return int(raw) if _PAGE_PARAM.fullmatch(raw) else None


def _normalise_tag(value: str) -> str:
    """A tag as ``?tag=`` compares it: inner whitespace collapsed, lower-cased."""
    return " ".join(value.split()).lower()


def _browse_view() -> dict[str, str]:
    """``url_for`` values for the requested ``/browse`` view: ``sort`` and ``tag`` (KAN-298).

    Only a known sort and a non-blank tag survive, so page links and the
    ``?page=1`` redirect are rebuilt from allow-listed keys, never the raw
    query string. The tag is matched case-insensitively and is cut to
    ``MAX_TAG_FILTER_LENGTH``.
    """
    view = {}
    sort = request.args.get("sort", "")
    if sort in BROWSE_SORTS:
        view["sort"] = sort
    tag = _normalise_tag(request.args.get("tag", ""))[:MAX_TAG_FILTER_LENGTH].rstrip()
    if tag:
        view["tag"] = tag
    return view


def _carries_tag(tags: list[Any], tag: str) -> bool:
    """Whether ``tags`` holds ``tag``, compared the way ``_browse_view`` normalises it."""
    return any(isinstance(t, str) and _normalise_tag(t) == tag for t in tags)


def _page_values(page: int) -> dict[str, int]:
    """``url_for`` values for a listing page: page 1 is the bare URL, never ``?page=1``."""
    return {"page": page} if page > 1 else {}


def _page_numbers(page: int, total_pages: int) -> list[int | None]:
    """Page numbers to link, ``None`` for an elided run (KAN-296).

    Always the first and last page plus ``PAGINATION_WINDOW`` either side of
    the current one. A gap of a single page shows that page rather than an
    ellipsis that would hide just one number.
    """
    shown = {1, total_pages}
    shown.update(
        range(max(1, page - PAGINATION_WINDOW), min(total_pages, page + PAGINATION_WINDOW) + 1)
    )
    numbers: list[int | None] = []
    previous = 0
    for number in sorted(shown):
        if number - previous == 2:
            numbers.append(previous + 1)
        elif number - previous > 2:
            numbers.append(None)
        numbers.append(number)
        previous = number
    return numbers


def _pagination(
    page: int, total_pages: int, page_url: Callable[[int], str]
) -> dict[str, Any] | None:
    """Template data for the numbered pagination nav; ``None`` on a single page."""
    if total_pages <= 1:
        return None
    return {
        "page": page,
        "total_pages": total_pages,
        "prev_url": page_url(page - 1) if page > 1 else None,
        "next_url": page_url(page + 1) if page < total_pages else None,
        "pages": [
            (
                {"gap": True}
                if number is None
                else {"number": number, "url": page_url(number), "current": number == page}
            )
            for number in _page_numbers(page, total_pages)
        ],
    }


def _hydrate_hub_page(hub: TagHub, members: list[Any], page: int) -> list[Recipe]:
    """Hydrate and re-verify ``Recipe`` rows for one page of a tag hub."""
    start = (page - 1) * HUB_PAGE_SIZE
    ids = [row.id for row in members[start : start + HUB_PAGE_SIZE]]
    # Recheck the catalog predicates during hydration: under READ COMMITTED, a row
    # can be unpublished or lose its slug after the lightweight catalog query.
    by_id = (
        {
            recipe.id: recipe
            for recipe in Recipe.query.filter(
                Recipe.id.in_(ids),
                Recipe.is_public.is_(True),
                Recipe.slug.isnot(None),
            ).all()
        }
        if ids
        else {}
    )
    recipes: list[Recipe] = []
    for recipe_id in ids:
        recipe = by_id.get(recipe_id)
        if recipe is None:
            continue
        # Tags can change between the catalog snapshot and hydration too; only
        # render recipes that still belong to this hub in their current data.
        if hub.slug not in {hub_slug_for_tag(tag) for tag in _recipe_tags(recipe.data or {})}:
            continue
        recipes.append(recipe)
    return recipes


def _hub_listing(
    slug: str, page: int, *, fresh: bool = False
) -> tuple[TagHub, list[Recipe], int, int] | None:
    """One page of the hub at ``slug``: the hub, the page's recipes, recipe count, page count.

    ``None`` when no public recipe carries the tag. The recipes are empty when
    ``page`` is past the last. A kept catalog scan can be older than a publish
    or an unpublish elsewhere, so a page it leaves with nothing to show is
    decided again on a fresh scan: a stale scan never hides a hub or a page
    that has recipes, and never produces an empty one.
    """
    rows = _hub_rows(slug, fresh=fresh)
    if not rows:
        return None
    hub = _hub_for(slug, rows)
    # ``row.id`` breaks ties so recipes created in the same second stay in a
    # stable order across requests: ``_catalog_tag_rows`` has no ``ORDER BY``,
    # so heap order alone would let the top cards and CollectionPage positions
    # drift between cache misses.
    members = sorted(rows, key=lambda row: (row.created_at or datetime.min, row.id), reverse=True)
    total_pages = max(1, ceil(len(members) / HUB_PAGE_SIZE))
    on_page = len(members[(page - 1) * HUB_PAGE_SIZE : page * HUB_PAGE_SIZE])
    recipes = _hydrate_hub_page(hub, members, page) if on_page else []
    if not recipes and not fresh:
        return _hub_listing(slug, page, fresh=True)
    # The count the page states is what the catalog holds less what hydration
    # just dropped, so a one-recipe hub never claims a recipe it does not show.
    total = len(members) - (on_page - len(recipes))
    return (hub, recipes, total, total_pages) if total else None


def _sitemap_hub_entries(recipes: list[Any]) -> list[dict[str, Any]]:
    """Build sitemap entry dicts for every indexable hub, from the catalog scan."""
    # KAN-274: lastmod from the hub's newest-changed member. Reuses the
    # ``recipes`` rows ``sitemap_xml`` already fetched. KAN-389: the curated
    # hubs first, in their order, then every other tag's hub by slug.
    hub_members = _hub_members(recipes)
    curated = [hub.slug for hub in _linkable_hubs(_counts_from_members(hub_members))]
    derived = sorted(
        slug
        for slug, rows in hub_members.items()
        if slug not in HUBS_BY_SLUG and _hub_indexable(len(rows))
    )
    entries: list[dict[str, Any]] = []
    for slug in (*curated, *derived):
        stamps = [
            row.updated_at or row.created_at
            for row in hub_members[slug]
            if row.updated_at or row.created_at
        ]
        entries.append(
            {
                "loc": _hub_slug_url(slug),
                "lastmod": max(stamps).date().isoformat() if stamps else None,
                "changefreq": "weekly",
                "priority": "0.7" if slug in HUBS_BY_SLUG else "0.5",
            }
        )
    return entries
