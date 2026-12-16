from datetime import datetime

from sqlalchemy import delete, event
from sqlalchemy.orm import deferred

from extensions import db
from models.recipe import Recipe


class RecipeStepImage(db.Model):  # type: ignore[name-defined]
    """The sketch for one step of a published recipe (KAN-472).

    Kept out of ``Recipe.data`` for the reason ``RecipeMetadata`` is: the app
    saves that blob from the browser's copy, and a server-side write there
    could be overwritten by the next save.

    One row per recipe and step text. ``step_hash`` is a digest of the step's
    text, so a reordered step keeps its sketch and an edited one is owed a new
    one instead of showing a drawing of what it used to say.

    A row with a ``version`` has a stored sketch: ``version`` names the bytes,
    in the bucket and in the public URL, so a redrawn sketch is a new URL.
    A row without one records failed attempts: how many, and why the last one
    failed. ``image_data`` holds the bytes only where no bucket is configured
    (local development and tests); with a bucket it stays NULL.
    """

    __tablename__ = "recipe_step_image"
    __table_args__ = (
        db.UniqueConstraint("recipe_id", "step_hash", name="uq_recipe_step_image_recipe_step"),
    )

    id = db.Column(db.Integer, primary_key=True)
    recipe_id = db.Column(
        db.String(36),
        db.ForeignKey("recipe.id", name="fk_recipe_step_image_recipe_id", ondelete="CASCADE"),
        nullable=False,
    )
    step_hash = db.Column(db.String(64), nullable=False)
    version = db.Column(db.String(32), nullable=True)
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    model = db.Column(db.String(64), nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.String(300), nullable=True)
    # Deferred: the page and the report read rows, never bytes.
    image_data = deferred(db.Column(db.LargeBinary, nullable=True))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )


@event.listens_for(Recipe, "before_delete")
def _delete_step_images_with_recipe(_mapper, connection, recipe):  # type: ignore[no-untyped-def]
    """Remove a deleted recipe's rows where the cascade is not enforced (local SQLite).

    Same reason and same shape as ``models.recipe_metadata``.
    """
    connection.execute(
        delete(RecipeStepImage.__table__).where(RecipeStepImage.recipe_id == recipe.id)
    )
