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
from services.oauth_flow import _merge_guest_session_into_user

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
        engine = sa.create_engine(f"postgresql+psycopg://postgres@127.0.0.1:{int(port)}/kan334")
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


def merge_guest(app, guest, user=1):
    with app.app_context():
        _merge_guest_session_into_user(db.session.get(User, user), guest)


def test_expired_session_restore_is_writable_after_adoption(app):
    owner = client(app)
    assert write(owner, fence(owner)).status_code == 201
    assert write(owner, fence(owner), delete=True).status_code == 200
    old_owner = fence(owner)
    guest = app.test_client()
    assert write(guest, fence(guest), restore=True, is_public=True).status_code == 201
    assert write(guest, fence(guest), personalNotes="restored").status_code == 201
    old_guest = fence(guest)
    with guest.session_transaction() as session:
        guest_id = session["session_id"]

    merge_guest(app, guest_id)
    assert write(owner, old_owner, restore=True).status_code == 412
    assert write(guest, old_guest, delete=True).status_code == 412
    adopted = fence(owner)
    assert not adopted["deleted"]
    assert adopted["recipe"]["is_public"] is False
    assert adopted["recipe"]["data"]["personalNotes"] == "restored"
    assert write(owner, adopted, personalNotes="after adoption").status_code == 201
    assert fence(owner)["recipe"]["data"]["personalNotes"] == "after adoption"
    assert write(owner, fence(owner), delete=True).status_code == 200
    deleted = fence(owner)
    assert deleted["deleted"] and deleted["recipe"] is None
    assert write(owner, deleted).status_code == 412
    assert write(owner, fence(owner), restore=True, is_public=True).status_code == 201
    assert fence(owner)["recipe"]["is_public"] is False


def test_expired_session_ordinary_save_cannot_recreate_a_deleted_id(app):
    owner = client(app)
    assert write(owner, fence(owner)).status_code == 201
    assert write(owner, fence(owner), delete=True).status_code == 200
    guest = client(app, None, "expired")
    ticket = fence(guest)
    assert not ticket["deleted"] and ticket["recipe"] is None
    assert write(guest, ticket).status_code == 409
    assert client(app, None, "legacy").post("/api/recipes", json=BODY).status_code == 409
    merge_guest(app, "expired")
    deleted = fence(owner)
    assert deleted["deleted"] and deleted["recipe"] is None
    assert write(owner, deleted).status_code == 412
    assert write(owner, fence(owner), restore=True).status_code == 201


@pytest.mark.parametrize("guarded", [False, True])
def test_legacy_guest_adoption_respects_account_fence(app, guarded):
    owner = client(app)
    if guarded:
        fence(owner)
    guest = client(app, None, "legacy")
    assert guest.post("/api/recipes", json=BODY).status_code == 201
    merge_guest(app, "legacy")
    assert owner.post("/api/recipes", json=BODY).status_code == (428 if guarded else 201)
    assert fence(owner)["recipe"]


def test_guest_save_waits_for_account_deletion(app, monkeypatch):
    owner = client(app)
    assert write(owner, fence(owner)).status_code == 201
    old = fence(owner)
    guest = client(app, None, "expired")
    stale = fence(guest)
    entered, release, attempting = Event(), Event(), Event()
    remove = recipes.delete_recipe

    def pause_delete(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return remove(*args, **kwargs)

    def delayed_edit():
        attempting.set()
        return write(guest, stale)

    monkeypatch.setattr(recipes, "delete_recipe", pause_delete)
    with ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(write, owner, old, delete=True)
        try:
            assert entered.wait(5)
            editing = pool.submit(delayed_edit)
            assert attempting.wait(5)
        finally:
            release.set()
        assert deleting.result().status_code == 200
        assert editing.result().status_code == 409
    merge_guest(app, "expired")
    assert fence(owner)["deleted"]


def test_adoption_invalidates_both_scopes_before_a_new_fence(app):
    owner = client(app)
    guest = client(app, None, "adopting")
    assert write(guest, fence(guest), personalNotes="guest").status_code == 201
    old_owner, old_guest = fence(owner), fence(guest)
    merge_guest(app, "adopting")
    for c, ticket in [(owner, old_owner), (guest, old_guest)]:
        assert write(c, ticket, personalNotes="late").status_code == 412
        assert write(c, ticket, delete=True).status_code == 412
    assert fence(owner)["recipe"]["data"]["personalNotes"] == "guest"
    assert fence(guest)["recipe"] is None


def test_other_session_or_account_cannot_clear_owner_tombstone(app):
    owner = client(app)
    assert write(owner, fence(owner)).status_code == 201
    assert write(owner, fence(owner), delete=True).status_code == 200
    merge_guest(app, "empty")
    assert write(owner, fence(owner)).status_code == 412
    guest = client(app, None, "other")
    assert write(guest, fence(guest), restore=True).status_code == 201
    merge_guest(app, "wrong")
    merge_guest(app, "other", user=2)
    assert fence(client(app, 2))["recipe"]
    deleted = fence(owner)
    assert deleted["deleted"] and deleted["recipe"] is None
    assert write(owner, deleted).status_code == 412


def test_rolled_back_adoption_keeps_both_scopes_and_their_revisions(app):
    owner = client(app)
    guest = client(app, None, "guest-restored")
    assert write(owner, fence(owner)).status_code == 201
    assert write(owner, fence(owner), delete=True).status_code == 200
    assert write(guest, fence(guest), restore=True).status_code == 201
    old_owner, old_guest = fence(owner), fence(guest)
    with app.app_context():
        transfer = revisions.lock_guest_transfer("r1", 1, "guest-restored")
        assert transfer is not None
        transfer.adopt()
        db.session.flush()
        db.session.rollback()
        state = db.session.get(RecipeWriteRevision, ("u:1", "r1"))
        assert state.deleted and state.revision == old_owner["revision"]
        assert db.session.get(Recipe, "r1").guest_session_id == "guest-restored"
    assert write(guest, old_guest, personalNotes="still guest").status_code == 201
    assert write(owner, old_owner).status_code == 412


def test_stale_transfer_candidate_no_longer_owned_by_guest_is_ignored(app):
    guest = client(app, None, "moved")
    assert write(guest, fence(guest)).status_code == 201
    merge_guest(app, "moved", user=2)
    with app.app_context():
        assert revisions.lock_guest_transfer("r1", 1, "moved") is None
        assert db.session.get(Recipe, "r1").user_id == 2


def test_deduplicated_guest_copy_does_not_clear_tombstone(app):
    owner = client(app)
    assert write(owner, fence(owner)).status_code == 201
    assert write(owner, fence(owner), delete=True).status_code == 200
    with app.app_context():
        db.session.add_all(
            [
                Recipe(id="original", name="Bread", user_id=1, source_slug="same", data={}),
                Recipe(
                    id="r1", name="Bread", guest_session_id="other", source_slug="same", data={}
                ),
            ]
        )
        db.session.commit()
    guest = client(app, None, "other")
    old = fence(guest)
    merge_guest(app, "other")
    assert write(guest, old).status_code == 412
    deleted = fence(owner)
    assert deleted["deleted"] and deleted["recipe"] is None
    assert write(owner, deleted).status_code == 412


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
