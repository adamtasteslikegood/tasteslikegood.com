"""Tests for migration b4d8f2a6c1e3, the recipe_nutrition table (KAN-424)."""

import sys
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

sys.path.append(str(Path(__file__).resolve().parent.parent))

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
NUTRITION = "b4d8f2a6c1e3"
CUISINE = "a7c3e9d1b5f2"


def test_nutrition_migration_follows_the_cuisine_migration_and_leaves_one_head():
    scripts = ScriptDirectory(str(MIGRATIONS))

    assert scripts.get_revision(NUTRITION).down_revision == CUISINE
    assert len(scripts.get_heads()) == 1


def test_nutrition_migration_creates_the_table_the_model_declares_and_downgrade_drops_it(
    tmp_path,
):
    from models.recipe_nutrition import RecipeNutrition

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE recipe (id VARCHAR(36) PRIMARY KEY)"))
    migration = ScriptDirectory(str(MIGRATIONS)).get_revision(NUTRITION).module

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
    inspector = sa.inspect(engine)
    columns = {column["name"]: column for column in inspector.get_columns("recipe_nutrition")}
    model = RecipeNutrition.__table__.columns
    assert set(columns) == set(model.keys())
    for name, column in columns.items():
        assert column["nullable"] == model[name].nullable, name
    assert [u["column_names"] for u in inspector.get_unique_constraints("recipe_nutrition")] == [
        ["recipe_id"]
    ]
    foreign_key = inspector.get_foreign_keys("recipe_nutrition")[0]
    assert foreign_key["referred_table"] == "recipe"
    assert foreign_key["options"].get("ondelete") == "CASCADE"

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()
    assert "recipe_nutrition" not in sa.inspect(engine).get_table_names()
