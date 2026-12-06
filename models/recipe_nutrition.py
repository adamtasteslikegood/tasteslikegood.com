from datetime import datetime

from sqlalchemy import delete, event

from extensions import db
from models.recipe import Recipe


class RecipeNutrition(db.Model):  # type: ignore[name-defined]
    """A recipe's computed per-serving nutrition, or why it has none (KAN-424).

    One row per recipe, written by ``services.recipe_nutrition`` and replaced
    when the recipe's ingredients or serving count change, or when the nutrition
    tables do: ``inputs_hash`` covers all three, so a row that no longer matches
    is stale and is not shown.

    ``status`` is ``ok`` or ``skipped``. An ``ok`` row carries ``per_serving``
    (the figures), ``detail`` (what each ingredient line counted as) and
    ``source`` (the FoodData Central datasets the figures came from). A
    ``skipped`` row carries the reasons in ``detail``, which is what the
    skipped-recipe report reads. ``computed_at`` is the date shown with the
    figures.
    """

    __tablename__ = "recipe_nutrition"
    __table_args__ = (db.UniqueConstraint("recipe_id", name="uq_recipe_nutrition_recipe_id"),)

    id = db.Column(db.Integer, primary_key=True)
    recipe_id = db.Column(
        db.String(36),
        db.ForeignKey("recipe.id", name="fk_recipe_nutrition_recipe_id", ondelete="CASCADE"),
        nullable=False,
    )
    inputs_hash = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(16), nullable=False)
    servings = db.Column(db.Integer, nullable=True)
    per_serving = db.Column(db.JSON, nullable=True)
    detail = db.Column(db.JSON, nullable=True)
    source = db.Column(db.JSON, nullable=True)
    computed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


@event.listens_for(Recipe, "before_delete")
def _delete_nutrition_with_recipe(_mapper, connection, recipe):  # type: ignore[no-untyped-def]
    """Remove a deleted recipe's nutrition where the database does not cascade.

    PostgreSQL does it through the foreign key; local SQLite runs without
    foreign-key enforcement (the same reason ``RecipeMetadata`` has this).
    """
    connection.execute(
        delete(RecipeNutrition.__table__).where(RecipeNutrition.recipe_id == recipe.id)
    )
