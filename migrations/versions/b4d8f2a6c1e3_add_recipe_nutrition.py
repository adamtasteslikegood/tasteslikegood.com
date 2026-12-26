"""add recipe_nutrition

KAN-424: per-serving nutrition computed from a recipe's ingredients against
USDA FoodData Central, stored with its source and date so the Recipe JSON-LD's
``nutrition`` and the page show the same dated figures. A recipe that cannot
be computed gets a row too, holding the reasons for the skipped-recipe report.

Revision ID: b4d8f2a6c1e3
Revises: a7c3e9d1b5f2
Create Date: 2026-12-06 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "b4d8f2a6c1e3"
down_revision = "a7c3e9d1b5f2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "recipe_nutrition",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("recipe_id", sa.String(length=36), nullable=False),
        sa.Column("inputs_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("servings", sa.Integer(), nullable=True),
        sa.Column("per_serving", sa.JSON(), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=True),
        sa.Column("source", sa.JSON(), nullable=True),
        sa.Column("computed_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["recipe_id"],
            ["recipe.id"],
            name="fk_recipe_nutrition_recipe_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("recipe_id", name="uq_recipe_nutrition_recipe_id"),
    )


def downgrade():
    op.drop_table("recipe_nutrition")
