"""add recipe_step_image

KAN-472: one sketch per step of a published recipe, for the step UI on
``/r/<slug>`` and ``HowToStep.image``. A table of its own rather than
``recipe.data``, which the app overwrites from the browser's copy.

Revision ID: b8d4f0a2c6e3
Revises: a7c3e9d1b5f2
Create Date: 2026-12-06 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "b8d4f0a2c6e3"
down_revision = "a7c3e9d1b5f2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "recipe_step_image",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("recipe_id", sa.String(length=36), nullable=False),
        sa.Column("step_hash", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("image_data", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["recipe_id"],
            ["recipe.id"],
            name="fk_recipe_step_image_recipe_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("recipe_id", "step_hash", name="uq_recipe_step_image_recipe_step"),
    )


def downgrade():
    op.drop_table("recipe_step_image")
