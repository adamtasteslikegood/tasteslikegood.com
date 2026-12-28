import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app
from extensions import db
from models import Recipe, RecipeFeedback, RecipeWriteRevision, User
from repositories import db_recipe_repository as recipes
from repositories import recipe_write_revision as revisions

PATH = "/api/recipes/r1"
BODY = {"id": "r1", "name": "Cornbread"}


def test_migration_adds_only_revision_metadata_and_downgrades(tmp_path):
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    revision = scripts.get_revision("88335b165c0a")
    assert revision.down_revision == "b4d8f2a6c1e3"
    assert len(scripts.get_heads()) == 1
    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration.db")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(sa.text("CREATE TABLE recipe(id VARCHAR(36) PRIMARY KEY)"))
        connection.execute(sa.text("INSERT INTO recipe VALUES ('r1')"))
        revision.module.upgrade()
        table = RecipeWriteRevision.__table__
        inspect = sa.inspect(connection)
        assert set(inspect.get_table_names()) == {"recipe", table.name}
        assert [c["name"] for c in inspect.get_columns(table.name)] == list(table.columns.keys())
        assert inspect.get_pk_constraint(table.name)["constrained_columns"] == [
            "owner",
            "recipe_id",
        ]
        assert not inspect.get_foreign_keys(table.name)
        revision.module.downgrade()
        assert sa.inspect(connection).get_table_names() == ["recipe"]
        assert connection.scalar(sa.text("SELECT id FROM recipe")) == "r1"


@pytest.fixture
def app(tmp_path):
    port = os.environ.get("RECIPE_TEST_POSTGRES_PORT")
    uri = f"sqlite:///{tmp_path}/recipes.db"
    if port:
        engine = sa.create_engine(f"postgresql://postgres@127.0.0.1:{int(port)}/kan334")
        schema = f"test_{uuid4().hex}"
        with engine.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
        uri = f"{engine.url}?options=-csearch_path%3D{schema}"
    app = create_app(TESTING=True, SQLALCHEMY_DATABASE_URI=uri, RECIPE_NUTRITION_ENABLED=False)
    try:
        with app.app_context():
            db.create_all()
            db.session.add_all([User(id=i, name="Chef", email=f"{i}@example.test") for i in (1, 2)])
            db.session.commit()
        yield app
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if port:
            with engine.begin() as connection:
                connection.execute(sa.schema.DropSchema(schema, cascade=True))
            engine.dispose()


def client(app, user=1, guest="guest"):
    c = app.test_client()
    with c.session_transaction() as session:
        session["user_id"] = user
        session["session_id"] = guest
    return c


def fence(c):
    result = c.post(PATH + "/write-fence", json={})
    assert result.status_code == 200
    assert result.cache_control.no_store
    return result.get_json()


def write(c, ticket, *, delete=False, restore=False, **values):
    headers = {"X-Recipe-Revision": ticket["revision"]}
    if restore:
        headers["X-Recipe-Restore"] = "1"
    if delete:
        return c.delete(PATH + "/write", headers=headers)
    return c.post(PATH + "/write", headers=headers, json={**BODY, **values})


def seed(app, mark_generated):
    with app.app_context():
        recipes.create_recipe(BODY, user_id=1)
        mark_generated("r1")


def test_create_delete_and_restore_consume_only_current_revision(app):
    c = client(app)
    first = fence(c)
    assert first["recipe"] is None and not first["deleted"]
    later = fence(c)
    assert write(c, first).status_code == 412
    assert write(c, later).status_code == 201
    assert write(c, later).status_code == 412
    save = fence(c)
    assert write(c, fence(c), delete=True).status_code == 200
    tombstone = fence(c)
    assert tombstone["deleted"] and tombstone["recipe"] is None
    assert write(c, save).status_code == 412
    assert write(c, tombstone).status_code == 412
    assert write(c, fence(c), restore=True, is_public=True).status_code == 201
    present = fence(c)
    assert not present["deleted"] and not present["recipe"]["is_public"]
    assert write(c, present, restore=True).status_code == 412
    assert write(c, first, delete=True).status_code == 412


@pytest.mark.parametrize("user,guest", [(1, "a"), (None, "a")])
def test_owner_and_guest_namespaces_and_publication_gates(app, user, guest):
    c = client(app, user, guest)
    ticket = fence(c)
    assert write(c, ticket, is_public=True).status_code == 201
    current = fence(c)
    assert current["recipe"]["is_public"] is False
    for outsider in [client(app, 2, guest), client(app, None, "b")]:
        other = fence(outsider)
        assert other["recipe"] is None and not other["deleted"]
        assert write(outsider, current, delete=True).status_code == 412
        assert write(outsider, other).status_code == 409
    assert write(c, current, personalNotes="owner").status_code == 201
    assert fence(c)["recipe"]["data"]["personalNotes"] == "owner"


def test_old_clients_can_write_before_but_cannot_bypass_a_fence(app):
    c = client(app)
    assert c.post("/api/recipes", json=BODY).status_code == 201
    assert c.put(PATH, json={"personalNotes": "original"}).status_code == 200
    guarded = fence(c)
    assert c.post("/api/recipes", json=BODY).status_code == 428
    assert c.put(PATH, json={"personalNotes": "stale"}).status_code == 428
    assert c.delete(PATH).status_code == 428
    assert c.post(PATH + "/write", json=BODY).status_code == 412
    assert write(c, guarded, id="other").status_code == 400
    assert fence(c)["recipe"]["data"]["personalNotes"] == "original"


@pytest.mark.parametrize("operation", ["publish", "delete", "create", "restore"])
def test_recovery_invalidates_request_arriving_late(app, mark_generated, monkeypatch, operation):
    if operation != "create":
        seed(app, mark_generated)
    c = client(app)
    if operation == "restore":
        assert write(c, fence(c), delete=True).status_code == 200
    delayed = fence(c)
    entered, release = Event(), Event()
    lock = revisions._lock

    def before_first_lock(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return lock(*args, **kwargs)

    monkeypatch.setattr(revisions, "_lock", before_first_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        older = pool.submit(
            write,
            client(app),
            delayed,
            delete=operation == "delete",
            restore=operation == "restore",
            is_public=operation == "publish",
        )
        try:
            assert entered.wait(5)
            recovery = fence(c)
            if operation == "delete":
                assert write(c, recovery, personalNotes="newer").status_code == 201
            elif operation == "publish":
                assert write(c, recovery, is_public=True).status_code == 201
                assert write(c, fence(c), is_public=False).status_code == 201
            else:
                assert write(c, recovery, restore=operation == "restore").status_code == 201
                assert write(c, fence(c), delete=True).status_code == 200
        finally:
            release.set()
        assert older.result().status_code == 412
    state = fence(c)
    if operation == "delete":
        assert state["recipe"]["data"]["personalNotes"] == "newer"
    elif operation == "publish":
        assert not state["recipe"]["is_public"]
    else:
        assert state["deleted"] and state["recipe"] is None


@pytest.mark.parametrize("delete", [False, True])
def test_recovery_waits_for_inflight_commit(app, mark_generated, monkeypatch, delete):
    seed(app, mark_generated)
    ticket = fence(client(app))
    entered, release, recovering = Event(), Event(), Event()
    method = "delete_recipe" if delete else "create_recipe"
    real = getattr(recipes, method)

    def before_recipe(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    def recover():
        c = client(app)
        recovering.set()
        return fence(c)

    monkeypatch.setattr(recipes, method, before_recipe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(write, client(app), ticket, delete=delete, is_public=True)
        try:
            assert entered.wait(5)
            reader = pool.submit(recover)
            assert recovering.wait(5)
            assert not reader.done()
        finally:
            release.set()
        assert writer.result().status_code == (200 if delete else 201)
        state = reader.result()
    assert state["deleted"] is delete
    if delete:
        assert state["recipe"] is None
    else:
        assert state["recipe"]["is_public"]
    assert write(client(app), ticket, delete=delete).status_code == 412


def test_failed_delete_does_not_commit_a_tombstone(app, mark_generated):
    seed(app, mark_generated)
    c = client(app)
    assert write(c, fence(c), is_public=True).status_code == 201
    assert write(c, fence(c), delete=True).status_code == 409
    state = fence(c)
    assert not state["deleted"] and state["recipe"]["is_public"]
    with app.app_context():
        assert db.session.get(Recipe, "r1").is_public


def test_publish_slug_retry_keeps_the_same_revision_transaction(app, mark_generated, monkeypatch):
    seed(app, mark_generated)
    with app.app_context():
        db.session.add(Recipe(id="other", user_id=2, name="Bread", slug="bread", data={}))
        db.session.commit()
    attempted = []

    def collide_once(*args, **kwargs):
        attempted.append(kwargs["skip"])
        return "bread" if len(attempted) == 1 else "bread-2"

    monkeypatch.setattr(recipes, "_resolve_public_slug", collide_once)
    c = client(app)
    ticket = fence(c)
    response = write(c, ticket, is_public=True)
    assert response.status_code == 201
    assert attempted == [frozenset(), frozenset({"bread"})]
    assert response.get_json()["slug"] == "bread-2"
    assert write(c, ticket, is_public=False).status_code == 412
    assert fence(c)["recipe"]["is_public"]


def test_concurrent_first_create_and_replay_have_one_winner(app):
    c = client(app)
    ticket = fence(c)
    start = Barrier(2)

    def submit(note):
        writer = client(app)
        start.wait(timeout=5)
        return write(writer, ticket, personalNotes=note).status_code, note

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, stale = sorted(pool.map(submit, ["one", "two"]))
    assert (winner[0], stale[0]) == (201, 412)
    assert fence(c)["recipe"]["data"]["personalNotes"] == winner[1]


def test_joint_delete_is_atomic_with_revision_and_feedback_choice(app):
    with app.app_context():
        db.session.add(Recipe(id="source", user_id=2, name="Bread", slug="bread", data={}))
        db.session.commit()
        db.session.add(Recipe(id="r1", user_id=1, name="Copy", source_recipe_id="source", data={}))
        db.session.add(RecipeFeedback(id=17, recipe_id="source", user_id=1, stars=5))
        db.session.commit()
    c = client(app)

    def remove(ticket, entry=17):
        return c.delete(
            PATH + "/write",
            query_string={"delete_feedback": "true", "expected_feedback_id": entry},
            headers={"X-Recipe-Revision": ticket["revision"]},
        )

    old = fence(c)
    assert remove(fence(c), 18).status_code == 409
    assert remove(old).status_code == 412
    with app.app_context():
        assert db.session.get(RecipeFeedback, 17).deleted_at is None
    assert remove(fence(c)).status_code == 200
    assert fence(c)["deleted"]
    with app.app_context():
        assert db.session.get(RecipeFeedback, 17).deleted_at is not None
