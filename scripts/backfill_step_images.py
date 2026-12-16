"""Draw the step sketches published recipes still lack, and report what is left (KAN-472).

Sketches are drawn after a recipe is published, from the queue. This script is
the other half: it draws them for recipes that were public before the feature
shipped, and for any step the queue missed. It calls the model itself, one
sketch at a time, through the same code the queue worker uses, so it needs the
Gemini key and, in production, the image bucket.

A missing sketch gets up to three tries (``MAX_ATTEMPTS``), counted on the step
across the queue and every run of this script. A run ends with a report: one
line for each recipe and step still without a sketch, with the reason.
Running it again is safe: steps that already have a sketch are skipped, so a
run that stops early loses nothing.

Usage:
    python scripts/backfill_step_images.py                    # draw, then report
    python scripts/backfill_step_images.py --dry-run          # report only
    python scripts/backfill_step_images.py --limit 3          # work on 3 recipes
    python scripts/backfill_step_images.py --slug <slug>      # only this recipe
    python scripts/backfill_step_images.py --retry-failed     # fresh tries for failed steps
    python scripts/backfill_step_images.py --redraw <slug>:<step>   # replace one sketch

``--redraw`` removes a stored sketch first and then draws the step again: the
way to take down a sketch that shows something it should not.

Exit codes: 0 = the run finished (steps may still be missing: read the
report), 1 = it stopped because no sketch can be drawn (key, model name or
quota) or a recipe failed outright.
"""

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent.parent))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("step-images")
# Two lines per model call otherwise, around the lines the report is made of.
for noisy in ("httpx", "google_genai", "google_genai.models"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# Between rounds on one recipe after a failed sketch: a moment for a passing
# fault to pass before the step's next try.
RETRY_PAUSE_SECONDS = 5


def published_recipe_ids(slugs: list[str] | None = None) -> list[str]:
    """Ids of the public recipes, canonical first, then oldest first.

    Ids only: rows from before the bucket migration carry their photo as
    base64 inside ``data``, and loading every public row at once is what ran
    the publish audit out of memory.
    """
    from extensions import db
    from models.recipe import Recipe

    query = db.session.query(Recipe.id).filter(Recipe.is_public.is_(True))
    if slugs:
        query = query.filter(Recipe.slug.in_(slugs))
    rows = query.order_by(Recipe.is_canonical.desc(), Recipe.created_at.asc(), Recipe.id).all()
    return [recipe_id for (recipe_id,) in rows]


def reset_failed(recipe_id: str) -> int:
    """Give a recipe's failed steps a fresh set of tries. Returns how many rows."""
    from extensions import db
    from models.recipe_step_image import RecipeStepImage

    count: int = RecipeStepImage.query.filter(
        RecipeStepImage.recipe_id == recipe_id, RecipeStepImage.version.is_(None)
    ).delete(synchronize_session=False)
    db.session.commit()
    return count


def drop_sketch(slug: str, position: int) -> bool:
    """Remove the stored sketch of one step of a public recipe. True when one was removed."""
    from config import GCS_BUCKET_NAME
    from extensions import db
    from models.recipe import Recipe
    from models.recipe_step_image import RecipeStepImage
    from services import gcs_service
    from services.step_images import recipe_steps, step_hash

    recipe = Recipe.query.filter(Recipe.slug == slug, Recipe.is_public.is_(True)).first()
    steps = recipe_steps(recipe) if recipe is not None else []
    if recipe is None or not 1 <= position <= len(steps):
        return False
    row = RecipeStepImage.query.filter_by(
        recipe_id=recipe.id, step_hash=step_hash(steps[position - 1])
    ).first()
    if row is None:
        return False
    recipe_id, version = recipe.id, row.version
    db.session.delete(row)
    db.session.commit()
    if version and GCS_BUCKET_NAME:
        gcs_service.delete_step_image(GCS_BUCKET_NAME, recipe_id, version)
    return True


def backfill_recipe(recipe_id: str) -> tuple[int, int]:
    """Draw one recipe's owed sketches until none has a try left. Returns (drawn, failed tries).

    Each round gives every owed step one try, so a step that keeps failing is
    tried ``MAX_ATTEMPTS`` times and then left for the report.
    """
    from extensions import db
    from models.recipe import Recipe
    from services.step_images import build_step_images, owed_steps

    drawn = failed = 0
    while True:
        recipe = db.session.get(Recipe, recipe_id)
        if recipe is None or not recipe.is_public or not owed_steps(recipe):
            return drawn, failed
        result = build_step_images(recipe)
        drawn += result.drawn
        failed += result.failed
        if result.failed and not result.unfinished:
            time.sleep(RETRY_PAUSE_SECONDS)


def report(recipe_ids: list[str]) -> tuple[int, int, list[str]]:
    """(steps, steps with a sketch, one line per step without one) for these recipes."""
    from extensions import db
    from models.recipe import Recipe
    from services.step_images import missing_steps, recipe_steps

    steps = with_sketch = 0
    lines: list[str] = []
    for recipe_id in recipe_ids:
        recipe = db.session.get(Recipe, recipe_id)
        if recipe is None or not recipe.is_public:
            continue
        total = len(recipe_steps(recipe))
        missing = missing_steps(recipe)
        steps += total
        with_sketch += total - len(missing)
        lines += [f"{recipe.slug} step {step.position}: {step.reason}" for step in missing]
        # One recipe in memory at a time.
        db.session.expunge_all()
    return steps, with_sketch, lines


def run(args: argparse.Namespace) -> int:
    from extensions import db
    from models.recipe import Recipe
    from services.step_images import StepImagesBusy, StepImagesUnavailable, owed_steps

    for target in args.redraw:
        slug, _, position = target.rpartition(":")
        if not slug or not position.isdigit():
            logger.error("--redraw takes <slug>:<step number>, got %r", target)
            return 1
        if args.dry_run:
            logger.info("Dry run: would remove the sketch of %s step %s.", slug, position)
        elif drop_sketch(slug, int(position)):
            logger.info("Removed the sketch of %s step %s.", slug, position)
        else:
            logger.warning("No stored sketch for %s step %s.", slug, position)
    slugs = list(args.slug) + [target.rpartition(":")[0] for target in args.redraw]
    recipe_ids = published_recipe_ids(slugs or None)
    logger.info("%d published recipe(s) in scope.", len(recipe_ids))

    stopped: str | None = None
    worked = drawn = failed = 0
    if not args.dry_run:
        for recipe_id in recipe_ids:
            if args.limit is not None and worked >= args.limit:
                break
            if args.retry_failed:
                reset_failed(recipe_id)
            recipe = db.session.get(Recipe, recipe_id)
            if recipe is None or not recipe.is_public or not owed_steps(recipe):
                db.session.expunge_all()
                continue
            worked += 1
            slug = recipe.slug
            try:
                recipe_drawn, recipe_failed = backfill_recipe(recipe_id)
            except StepImagesBusy:
                db.session.rollback()
                logger.warning("skip %s: another build holds it, or the cache is down", slug)
                continue
            except StepImagesUnavailable as e:
                db.session.rollback()
                stopped = str(e)
                break
            except Exception as e:  # noqa: BLE001 - one bad recipe must not end the run
                db.session.rollback()
                logger.error("%s failed: %s", slug, e)
                stopped = stopped or f"{slug} failed: {e}"
                continue
            drawn += recipe_drawn
            failed += recipe_failed
            logger.info("%s: %d drawn, %d failed tries", slug, recipe_drawn, recipe_failed)
            db.session.expunge_all()
        logger.info("Drew %d sketch(es) for %d recipe(s); %d failed tries.", drawn, worked, failed)

    steps, with_sketch, lines = report(recipe_ids)
    logger.info(
        "Report: %d recipe(s), %d step(s), %d with a sketch, %d without.",
        len(recipe_ids),
        steps,
        with_sketch,
        len(lines),
    )
    for line in lines:
        logger.info("MISSING %s", line)
    if stopped:
        logger.error("Stopped early: %s", stopped)
        return 1
    return 0


def main(argv: list[str] | None = None, app: Any = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true", help="report only; draw nothing")
    parser.add_argument("--limit", type=int, help="work on at most this many recipes")
    parser.add_argument("--slug", action="append", default=[], help="only this recipe (repeatable)")
    parser.add_argument(
        "--retry-failed", action="store_true", help="give failed steps a fresh set of tries"
    )
    parser.add_argument(
        "--redraw",
        action="append",
        default=[],
        metavar="SLUG:STEP",
        help="remove one stored sketch and draw that step again (repeatable)",
    )
    args = parser.parse_args(argv)

    if app is None:
        from app import create_app

        app = create_app()
    with app.app_context():
        return run(args)


if __name__ == "__main__":
    sys.exit(main())
