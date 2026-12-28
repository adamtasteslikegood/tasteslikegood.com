"""add recipe write revision

Revision ID: 88335b165c0a
Revises: b4d8f2a6c1e3
Create Date: 2026-12-28 03:10:06.838688

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "88335b165c0a"
down_revision = "b4d8f2a6c1e3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "recipe_write_revision",
        sa.Column("owner", sa.String(length=66), nullable=False),
        sa.Column("recipe_id", sa.String(length=36), nullable=False),
        sa.Column("revision", sa.String(length=36), nullable=True),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("owner", "recipe_id"),
    )


def downgrade():
    op.drop_table("recipe_write_revision")
