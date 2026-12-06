"""Tests for migration a7c3e9d1b5f2, recipe_metadata.cuisine (KAN-423).

The migration was written on d9b3e7a1c5f4 before the recipe feedback migration
(a7f3c9e1b2d4) took that parent. Two revisions on one parent are two heads, and
``flask db upgrade`` then leaves the schema incomplete, so it sits on the
feedback migration instead.
"""

import sys
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

sys.path.append(str(Path(__file__).resolve().parent.parent))

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
CUISINE = "a7c3e9d1b5f2"
FEEDBACK = "a7f3c9e1b2d4"


def test_cuisine_migration_follows_recipe_feedback_and_leaves_one_head():
    scripts = ScriptDirectory(str(MIGRATIONS))

    assert scripts.get_revision(CUISINE).down_revision == FEEDBACK
    # One head, whichever migration it is by now (KAN-472 follows this one).
    assert len(scripts.get_heads()) == 1


def _columns(engine):
    return {column["name"]: column for column in sa.inspect(engine).get_columns("recipe_metadata")}


def test_cuisine_migration_adds_a_nullable_column_and_downgrade_removes_it(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE recipe_metadata ("
                "id INTEGER PRIMARY KEY, recipe_id TEXT NOT NULL, version INTEGER NOT NULL, "
                "seo_title TEXT NOT NULL)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO recipe_metadata (id, recipe_id, version, seo_title) "
                "VALUES (1, 'r1', 1, 'Vegan Cornbread')"
            )
        )
    migration = ScriptDirectory(str(MIGRATIONS)).get_revision(CUISINE).module

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
    cuisine = _columns(engine)["cuisine"]
    assert cuisine["nullable"] is True
    with engine.begin() as conn:
        # A version written before the column existed is undecided, not "none".
        assert conn.execute(sa.text("SELECT cuisine FROM recipe_metadata")).scalar() is None

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()
    assert "cuisine" not in _columns(engine)
