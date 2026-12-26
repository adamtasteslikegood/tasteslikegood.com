"""Which published recipes could get nutrition, and why others are skipped (KAN-424).

A recipe emits per-serving nutrition only when every ingredient resolves
against the tables in services/nutrition/data. This report runs the same
calculation over a set of recipes and lists, for each one that is skipped,
every reason: the charter's "each skipped recipe is reported with its reason".

``db`` reads every public recipe in this environment's database. ``--write``
also stores each result and requires RECIPE_NUTRITION_ENABLED=true::

    uv run python scripts/recipe_nutrition_report.py db
    uv run python scripts/recipe_nutrition_report.py db --write

``site`` reads a live site from outside, through its sitemap and the public
recipe API, and computes with this checkout's tables: what the site would show
with nutrition enabled::

    uv run python scripts/recipe_nutrition_report.py site https://www.tasteslikegood.org

``dir`` does the same over a directory of saved ``<slug>.json`` recipe files.

Output is Markdown on stdout. Exit status is 0 whenever the report ran: a
skipped recipe is a finding, not a failure.
"""

import argparse
import json
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

sys.path.append(str(Path(__file__).resolve().parent.parent))

from services.nutrition.calculator import REASON_TEXT, compute  # noqa: E402
from services.nutrition.tables import load_tables  # noqa: E402

USER_AGENT = {"User-Agent": "tlg-nutrition-report/1.0 (KAN-424)"}


def _get(url: str) -> str:
    request = urllib.request.Request(url, headers=USER_AGENT)
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        text: str = response.read().decode("utf-8", "replace")
        return text


def _reason_text(reason: dict[str, str]) -> str:
    text = REASON_TEXT.get(reason["code"], reason["code"])
    subject = reason.get("ingredient", "")
    detail = reason.get("detail", "")
    if reason["code"] == "yield_missing":
        return f"servings is {detail}: {text}"
    if subject and detail:
        return f"{subject} ({detail}): {text}"
    return f"{subject or detail}: {text}" if subject or detail else text


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def build_report(recipes: Iterable[tuple[str, Any]], title: str) -> str:
    """The Markdown report for ``(slug, recipe data)`` pairs."""
    tables = load_tables()
    shown: list[tuple[str, dict[str, Any]]] = []
    skipped: list[tuple[str, list[dict[str, str]]]] = []
    for slug, data in sorted(recipes, key=lambda pair: pair[0]):
        result = compute(data, tables)
        if result["status"] == "ok":
            shown.append((slug, result))
        else:
            skipped.append((slug, result["reasons"]))
    total = len(shown) + len(skipped)
    by_code: Counter[str] = Counter()
    unmatched: Counter[str] = Counter()
    for _, reasons in skipped:
        by_code.update({reason["code"] for reason in reasons})
        unmatched.update(
            {
                tables.normalise(reason.get("ingredient", ""))
                for reason in reasons
                if reason["code"] == "ingredient_unmatched"
            }
        )
    share = f"{100 * len(shown) / total:.0f}%" if total else "n/a"
    lines = [
        f"# Recipe nutrition coverage: {title}",
        "",
        f"- Recipes read: {total}",
        f"- Would show nutrition: {len(shown)} ({share})",
        f"- Skipped: {len(skipped)}",
        f"- Nutrition tables version: {tables.version}",
        "",
        "## Why recipes are skipped",
        "",
        "A recipe can have several reasons; each is counted once per recipe.",
        "",
        "| Reason | Recipes |",
        "| --- | --- |",
    ]
    lines += [f"| {REASON_TEXT.get(c, c)} | {n} |" for c, n in by_code.most_common()]
    lines += ["", "## Ingredients not in the map, by recipes they block", ""]
    lines += ["| Ingredient | Recipes |", "| --- | --- |"]
    lines += [f"| {_cell(name)} | {n} |" for name, n in unmatched.most_common() if name]
    lines += ["", "## Recipes that would show nutrition", ""]
    lines += ["| Recipe | Servings | Calories per serving | Fields |", "| --- | --- | --- | --- |"]
    for slug, result in shown:
        per_serving = result["per_serving"]
        lines.append(
            f"| {slug} | {result['servings']} | {per_serving['kcal']:.0f} | {len(per_serving)} |"
        )
    lines += ["", "## Skipped recipes and every reason", ""]
    for slug, reasons in skipped:
        lines.append(f"- **{slug}**")
        lines += [f"  - {_cell(_reason_text(reason))}" for reason in reasons]
    return "\n".join(lines) + "\n"


def recipes_from_site(base_url: str) -> list[tuple[str, Any]]:
    base_url = base_url.rstrip("/")
    slugs = sorted(set(re.findall(r"<loc>[^<]*/r/([^<]+)</loc>", _get(f"{base_url}/sitemap.xml"))))
    return [(slug, json.loads(_get(f"{base_url}/api/recipes/public/{slug}"))) for slug in slugs]


def recipes_from_dir(path: Path) -> list[tuple[str, Any]]:
    return [
        (file.stem, json.loads(file.read_text(encoding="utf-8")))
        for file in sorted(path.glob("*.json"))
    ]


def recipes_from_db(write: bool, app: Any = None) -> list[tuple[str, Any]]:
    from app import create_app
    from models.recipe import Recipe
    from services.recipe_nutrition import (
        RecipeNoLongerPublic,
        nutrition_enabled,
        nutrition_inputs,
        store_nutrition,
    )

    app = app or create_app()
    with app.app_context():
        if write and not nutrition_enabled():
            raise SystemExit("db --write requires RECIPE_NUTRITION_ENABLED=true")
        pairs: list[tuple[str, Any]] = []
        for recipe in Recipe.query.filter_by(is_public=True).order_by(Recipe.slug).all():
            if write:
                try:
                    store_nutrition(recipe)
                except RecipeNoLongerPublic:
                    continue
            pairs.append((recipe.slug or recipe.id, nutrition_inputs(recipe)))
        return pairs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    db_mode = modes.add_parser("db", help="every public recipe in this environment's database")
    db_mode.add_argument("--write", action="store_true", help="also store each result")
    modes.add_parser("site", help="a live site, read from outside").add_argument("base_url")
    modes.add_parser("dir", help="a directory of saved recipe JSON").add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "db":
        recipes, title = recipes_from_db(args.write), "this environment's database"
    elif args.mode == "site":
        recipes, title = recipes_from_site(args.base_url), args.base_url
    else:
        recipes, title = recipes_from_dir(args.path), str(args.path)
    sys.stdout.write(build_report(recipes, title))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
