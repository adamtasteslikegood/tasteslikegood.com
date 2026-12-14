"""Recipe feedback, Phase 1 (KAN-356, docs/designs/recipe-feedback.md).

Covers the KAN-356 acceptance list on the server side:
- eligibility at submission (saved copy by source_recipe_id, no slug fallback; author rule)
- one active entry per account per recipe; identical replay no-op; changed payload 409
- caps (1..5 stars, 1,000-character note, 50 cook rows on the public page)
- the 24 hours (R8), worked out at read time with one predicate (E4)
- delete and post again (R7); a hide survives it (O1)
- moderation: held notes, trust (A1, R3-6), moderator list fails closed (R2)
- mail never fails a write; disabled mail logs feedback_moderation_email_skipped (R3)
- the public page states (R9, R10), aggregateRating only at 3 cooks, escaping,
  the Markdown view (R16)
- regressions: no-entry JSON-LD unchanged; guest merge keeps source_recipe_id (T6)
"""

import base64
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from blueprints import feedback_bp  # noqa: E402
from blueprints.auth_api_bp import _merge_guest_session_into_user  # noqa: E402
from blueprints.feedback_bp import public_feedback_summary  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.recipe_feedback import RecipeFeedback  # noqa: E402
from models.user import User  # noqa: E402
from services import feedback_mail  # noqa: E402

MODERATOR_EMAIL = "adam@example.com"
OLD = timedelta(days=30)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.setenv("FEEDBACK_MODERATOR_EMAILS", MODERATOR_EMAIL)
    monkeypatch.delenv("FEEDBACK_MODERATION_EMAIL_ENABLED", raising=False)
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-token")
    flask_app = create_app(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        WTF_CSRF_ENABLED=False,
    )
    with flask_app.app_context():
        db.create_all()
        yield flask_app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def _user(email, name="Sam Rivera", age=OLD):
    row = User(email=email, name=name, created_at=datetime.utcnow() - age)
    db.session.add(row)
    db.session.commit()
    return row


def _recipe(name="Classic Meringue Cookies", slug="classic-meringue-cookies", owner=None, **kw):
    row = Recipe(
        id=str(uuid.uuid4()),
        user_id=owner.id if owner else None,
        name=name,
        slug=slug,
        is_public=kw.pop("public", True),
        data={"name": name, "description": f"{name} description"},
        **kw,
    )
    db.session.add(row)
    db.session.commit()
    return row


def _copy(target, cook, *, by_id=True):
    """A cook's saved copy. ``by_id=False`` is an older slug-only copy (A4)."""
    row = Recipe(
        id=str(uuid.uuid4()),
        user_id=cook.id,
        name=target.name,
        is_public=False,
        source_recipe_id=target.id if by_id else None,
        source_slug=target.slug,
        data={"name": target.name},
    )
    db.session.add(row)
    db.session.commit()
    return row


def _sign_in(client, user):
    with client.session_transaction() as sess:
        sess["user_id"] = user.id


def _post(client, target, stars=5, note=None):
    body = {"stars": stars}
    if note is not None:
        body["note"] = note
    return client.post(f"/api/feedback/{target.id}", json=body)


def _delete_copy_and_feedback(client, copy_id, entry_id):
    return client.delete(
        f"/api/recipes/{copy_id}",
        query_string={"delete_feedback": "true", "expected_feedback_id": str(entry_id)},
    )


@pytest.fixture
def world(app):
    author = _user("author@example.com", name="Ada Author")
    target = _recipe(owner=author)
    return author, target


def _cook_with_copy(target, email, name="Sam Rivera", age=OLD):
    cook = _user(email, name=name, age=age)
    _copy(target, cook)
    return cook


# --------------------------------------------------------------------------
# Eligibility and the entry
# --------------------------------------------------------------------------


def test_guest_is_refused_everywhere(client, world):
    _, target = world
    assert client.get(f"/api/feedback/{target.id}").status_code == 401
    assert _post(client, target).status_code == 401
    assert client.delete(f"/api/feedback/{target.id}").status_code == 401


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_authenticated_feedback_reads_are_private_and_not_stored(client, world, moderator, method):
    _, target = world
    _copy(target, moderator)
    paths = [
        f"/api/feedback/{target.id}",
        "/api/feedback/moderation",
        f"/api/feedback/moderation/lookup?slug={target.slug}",
    ]
    for path in paths:
        response = client.open(path, method=method)
        assert response.status_code == 401
        assert response.headers["Cache-Control"] == "private, no-store"

    _sign_in(client, moderator)
    for path in paths:
        response = client.open(path, method=method)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"


def test_cook_without_saved_copy_is_refused(client, world):
    _, target = world
    cook = _user("cook@example.com")
    _sign_in(client, cook)
    assert _post(client, target).status_code == 403
    assert client.get(f"/api/feedback/{target.id}").status_code == 404


def test_delete_saved_copy_and_feedback_is_owner_scoped_and_fences_replay(client, world):
    author, target = world
    cook = _user("cook@example.com")
    copy_id = _copy(target, cook).id
    _sign_in(client, author)
    author_entry_id = _post(client, target).json["entry"]["id"]
    _sign_in(client, cook)
    entry_id = _post(client, target).json["entry"]["id"]

    assert _delete_copy_and_feedback(client, copy_id, author_entry_id).status_code == 409
    assert db.session.get(Recipe, copy_id) is not None
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is None

    _sign_in(client, author)
    assert _delete_copy_and_feedback(client, copy_id, entry_id).status_code == 404
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is None
    _sign_in(client, cook)
    assert _delete_copy_and_feedback(client, copy_id, entry_id).status_code == 200
    assert db.session.get(Recipe, copy_id) is None
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is not None
    assert db.session.get(RecipeFeedback, author_entry_id).deleted_at is None

    assert _delete_copy_and_feedback(client, copy_id, entry_id).status_code == 404
    assert _post(client, target).status_code == 403
    restored = Recipe(
        id=copy_id,
        user_id=cook.id,
        name=target.name,
        is_public=False,
        source_recipe_id=target.id,
        data={"name": target.name},
    )
    db.session.add(restored)
    db.session.commit()
    newer_id = _post(client, target, stars=3).json["entry"]["id"]
    stale = _delete_copy_and_feedback(client, restored.id, entry_id)
    assert stale.status_code == 409
    assert stale.json["code"] == "feedback_changed"
    assert db.session.get(Recipe, copy_id) is not None
    assert db.session.get(RecipeFeedback, newer_id).deleted_at is None


@pytest.mark.parametrize(
    ("operation", "table"),
    [("UPDATE OF deleted_at", "recipe_feedback"), ("DELETE", "recipe")],
)
def test_delete_saved_copy_and_feedback_rolls_back_either_failed_write(
    client, world, operation, table
):
    _, target = world
    cook = _user("cook@example.com")
    copy_id = _copy(target, cook).id
    _sign_in(client, cook)
    entry_id = _post(client, target).json["entry"]["id"]
    db.session.execute(
        text(
            f"CREATE TRIGGER refuse_delete BEFORE {operation} ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
    )
    db.session.commit()

    assert _delete_copy_and_feedback(client, copy_id, entry_id).status_code == 500
    assert db.session.get(Recipe, copy_id) is not None
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is None

    db.session.execute(text("DROP TRIGGER refuse_delete"))
    db.session.commit()
    assert _delete_copy_and_feedback(client, copy_id, entry_id).status_code == 200
    assert db.session.get(Recipe, copy_id) is None
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is not None


def test_recipe_delete_only_removes_feedback_with_valid_opt_in(client, world):
    author, target = world
    cook = _user("cook@example.com")
    copy_id = _copy(target, cook).id
    assert _delete_copy_and_feedback(client, copy_id, 1).status_code == 401
    _sign_in(client, cook)
    entry_id = _post(client, target).json["entry"]["id"]

    assert client.delete(f"/api/recipes/{copy_id}?delete_feedback=true").status_code == 400
    assert _delete_copy_and_feedback(client, copy_id, "1.5").status_code == 400
    assert db.session.get(Recipe, copy_id) is not None
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is None

    assert client.delete(f"/api/recipes/{copy_id}").status_code == 200
    assert db.session.get(RecipeFeedback, entry_id).deleted_at is None

    _sign_in(client, author)
    author_entry_id = _post(client, target).json["entry"]["id"]
    private_id = _recipe(owner=author, slug=None, public=False).id
    assert _delete_copy_and_feedback(client, private_id, author_entry_id).status_code == 400
    assert db.session.get(Recipe, private_id) is not None
    assert db.session.get(RecipeFeedback, author_entry_id).deleted_at is None


def test_cook_post_locks_saved_copy_eligibility_but_get_and_author_post_do_not(client, world):
    author, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    eligibility_reads = []

    def record_read(execution):
        if execution.is_select:
            sql = str(execution.statement.compile(dialect=postgresql.dialect()))
            if "WHERE recipe.user_id =" in sql and "AND recipe.source_recipe_id =" in sql:
                eligibility_reads.append(sql)

    event.listen(Session, "do_orm_execute", record_read)
    try:
        _sign_in(client, cook)
        assert client.get(f"/api/feedback/{target.id}").status_code == 200
        assert _post(client, target).status_code == 201
        _sign_in(client, author)
        assert _post(client, target).status_code == 201
    finally:
        event.remove(Session, "do_orm_execute", record_read)

    assert len(eligibility_reads) == 2
    assert "FOR" not in eligibility_reads[0]
    assert eligibility_reads[1].strip().endswith("FOR KEY SHARE")


def test_cook_with_slug_only_copy_is_refused(client, world):
    """No slug fallback: a copy without source_recipe_id gets no control (A4)."""
    _, target = world
    cook = _user("cook@example.com")
    _copy(target, cook, by_id=False)
    _sign_in(client, cook)
    response = _post(client, target)
    assert response.status_code == 403
    assert response.get_json()["code"] == "not_eligible"


def test_cook_with_saved_copy_posts_and_note_is_held(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    response = _post(client, target, stars=4, note="Used oat milk.")
    assert response.status_code == 201
    entry = response.get_json()["entry"]
    assert entry["stars"] == 4
    assert entry["note_status"] == "held"


def test_copy_of_renamed_source_is_still_eligible(client, world):
    """O6: the copy carries the old slug but the same source_recipe_id."""
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    target.slug = "renamed-meringue-cookies"
    db.session.commit()
    _sign_in(client, cook)
    assert _post(client, target).status_code == 201


def test_author_posts_without_a_copy(client, world):
    author, target = world
    _sign_in(client, author)
    response = _post(client, target, stars=5)
    assert response.status_code == 201
    state = client.get(f"/api/feedback/{target.id}").get_json()
    assert state["role"] == "author"
    assert state["entry"]["stars"] == 5
    assert state["can_post"] is False


@pytest.mark.parametrize("stars", [0, 6, "5", True, None, 4.5])
def test_stars_outside_one_to_five_are_400(client, world, stars):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    response = client.post(f"/api/feedback/{target.id}", json={"stars": stars})
    assert response.status_code == 400


def test_note_cap_is_one_thousand_characters(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    assert _post(client, target, note="x" * 1001).status_code == 400
    assert _post(client, target, note="x" * 1000).status_code == 201


def test_identical_replay_is_a_noop_and_changed_payload_is_409(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    assert _post(client, target, stars=4, note="Nice").status_code == 201
    replay = _post(client, target, stars=4, note="Nice")
    assert replay.status_code == 200
    assert replay.get_json()["replayed"] is True
    changed = _post(client, target, stars=3, note="Nice")
    assert changed.status_code == 409
    assert changed.get_json()["code"] == "entry_exists"
    assert RecipeFeedback.query.filter_by(user_id=cook.id).count() == 1


def test_unpublished_target_is_409(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    target.is_public = False
    db.session.commit()
    _sign_in(client, cook)
    response = _post(client, target)
    assert response.status_code == 409
    assert response.get_json()["code"] == "recipe_not_public"


def test_source_unpublished_entry_still_shown_and_deletable(client, world):
    """R3-4: the entry, its status and delete; no new entry can be made."""
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    _post(client, target, note="Good")
    target.is_public = False
    db.session.commit()
    state = client.get(f"/api/feedback/{target.id}").get_json()
    assert state["target_public"] is False
    assert state["entry"]["note_status"] == "held"
    assert state["can_post"] is False
    assert client.delete(f"/api/feedback/{target.id}").status_code == 200


def test_delete_keeps_the_row_and_allows_a_new_entry(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    _post(client, target, stars=2)
    assert client.delete(f"/api/feedback/{target.id}").status_code == 200
    assert client.get(f"/api/feedback/{target.id}").get_json()["entry"] is None
    assert _post(client, target, stars=5).status_code == 201
    rows = RecipeFeedback.query.filter_by(user_id=cook.id).all()
    assert len(rows) == 2
    assert sum(1 for row in rows if row.deleted_at is None) == 1


def test_delete_needs_no_saved_copy(client, world):
    """An entry outlives its saved copy; delete is ownership only."""
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    _post(client, target)
    Recipe.query.filter_by(user_id=cook.id).delete()
    db.session.commit()
    assert client.delete(f"/api/feedback/{target.id}").status_code == 200


def test_trusted_account_note_publishes_without_review(client, world):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    cook.feedback_trusted = True
    db.session.commit()
    _sign_in(client, cook)
    assert _post(client, target, note="Great").get_json()["entry"]["note_status"] == "published"


def test_new_account_posts_and_is_told_when_it_shows(client, world):
    """R8: account age never refuses; the cook gets the date and time."""
    _, target = world
    cook = _cook_with_copy(target, "new@example.com", age=timedelta(hours=1))
    _sign_in(client, cook)
    assert _post(client, target).status_code == 201
    state = client.get(f"/api/feedback/{target.id}").get_json()
    assert state["account_new"] is True
    shows = datetime.fromisoformat(state["visible_from"])
    assert shows == cook.created_at + timedelta(hours=24)


# --------------------------------------------------------------------------
# Moderation
# --------------------------------------------------------------------------


def _moderate(client, entry_id, action):
    return client.post(f"/api/feedback/moderation/{entry_id}/{action}")


@pytest.fixture
def moderator(app):
    return _user(MODERATOR_EMAIL, name="Adam Schoen")


def _held_entry(client, target, email, note="Used oat milk."):
    cook = _cook_with_copy(target, email)
    _sign_in(client, cook)
    entry_id = _post(client, target, note=note).get_json()["entry"]["id"]
    return cook, entry_id


def test_non_moderator_is_refused_every_action(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, cook)
    assert client.get("/api/feedback/moderation").status_code == 403
    for action in ("approve", "reject", "hide-note", "hide-entry", "show-again"):
        assert _moderate(client, entry_id, action).status_code == 403


def test_missing_moderator_setting_refuses_everyone(client, world, moderator, monkeypatch):
    _, target = world
    _, entry_id = _held_entry(client, target, "cook@example.com")
    monkeypatch.delenv("FEEDBACK_MODERATOR_EMAILS")
    _sign_in(client, moderator)
    assert client.get("/api/feedback/moderation").status_code == 403
    assert _moderate(client, entry_id, "approve").status_code == 403


def test_auth_me_says_whether_the_account_moderates(client, moderator):
    with client.session_transaction() as sess:
        sess["user_id"] = moderator.id
        sess["credentials"] = {"token": "t"}
        sess["user_info"] = {"email": MODERATOR_EMAIL}
    assert client.get("/api/auth/me").get_json()["is_moderator"] is True
    other = _user("other@example.com")
    with client.session_transaction() as sess:
        sess["user_id"] = other.id
    assert client.get("/api/auth/me").get_json()["is_moderator"] is False


def test_approve_trusts_the_account_and_later_notes_publish(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, moderator)
    assert _moderate(client, entry_id, "approve").status_code == 200
    assert db.session.get(User, cook.id).feedback_trusted is True

    second = _recipe(name="Oat Cookies", slug="oat-cookies", owner=world[0])
    _copy(second, cook)
    _sign_in(client, cook)
    assert _post(client, second, note="Also good").get_json()["entry"]["note_status"] == (
        "published"
    )


def test_note_posted_after_moderator_revokes_trust_is_held(client, world, moderator):
    author, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    second = _recipe(name="Oat Cookies", slug="oat-cookies", owner=author)
    _copy(second, cook)

    _sign_in(client, moderator)
    assert _moderate(client, entry_id, "approve").status_code == 200
    assert _moderate(client, entry_id, "hide-note").status_code == 200

    _sign_in(client, cook)
    response = _post(client, second, note="Also good")
    assert response.status_code == 201
    assert response.get_json()["entry"]["note_status"] == "held"


def test_hidden_held_entry_cannot_be_approved_or_restore_trust(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, moderator)
    assert _moderate(client, entry_id, "hide-entry").status_code == 200

    response = _moderate(client, entry_id, "approve")
    assert response.status_code == 409
    assert response.get_json()["code"] == "entry_hidden"
    assert db.session.get(RecipeFeedback, entry_id).note_status == "held"
    assert db.session.get(User, cook.id).feedback_trusted is False


def test_hide_entry_revokes_trust_granted_while_it_waited(client, world, moderator, monkeypatch):
    """A moderator hides their own entry while another request approves it.

    The hide reads the signed-in moderator, who is the cook here, before it gets
    the entry lock, so its copy of the account predates the approval's commit.
    """
    _, target = world
    _copy(target, moderator)
    _sign_in(client, moderator)
    entry_id = _post(client, target, note="Mine").get_json()["entry"]["id"]
    read_moderator = feedback_bp._require_moderator

    def approval_commits_after_the_read():
        result = read_moderator()
        with Session(db.engine) as other:
            other.get(RecipeFeedback, entry_id).note_status = "approved"
            other.get(User, moderator.id).feedback_trusted = True
            other.commit()
        return result

    monkeypatch.setattr(feedback_bp, "_require_moderator", approval_commits_after_the_read)
    assert _moderate(client, entry_id, "hide-entry").status_code == 200

    db.session.expire_all()
    assert db.session.get(RecipeFeedback, entry_id).entry_hidden is True
    assert db.session.get(User, moderator.id).feedback_trusted is False


def test_reject_keeps_stars_and_account_stays_held(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, moderator)
    response = _moderate(client, entry_id, "reject")
    assert response.get_json()["entry"]["note_status"] == "rejected"
    assert db.session.get(User, cook.id).feedback_trusted is False
    assert public_feedback_summary(target)["count"] == 1
    assert _moderate(client, entry_id, "approve").status_code == 409


def test_hide_note_returns_account_to_held_and_keeps_other_notes(client, world, moderator):
    author, target = world
    cook, first_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, moderator)
    _moderate(client, first_id, "approve")
    second = _recipe(name="Oat Cookies", slug="oat-cookies", owner=author)
    _copy(second, cook)
    _sign_in(client, cook)
    second_id = _post(client, second, note="Also good").get_json()["entry"]["id"]

    _sign_in(client, moderator)
    assert _moderate(client, first_id, "hide-note").status_code == 200
    assert db.session.get(User, cook.id).feedback_trusted is False
    assert db.session.get(RecipeFeedback, second_id).note_status == "published"
    summary = public_feedback_summary(target)
    assert summary["count"] == 1
    assert [(row["stars"], row["text"]) for row in summary["cook_rows"]] == [(5, None)]

    third = _recipe(name="Rice Pudding", slug="rice-pudding", owner=author)
    _copy(third, cook)
    _sign_in(client, cook)
    third_id = _post(client, third, note="Held again").get_json()["entry"]["id"]
    assert db.session.get(RecipeFeedback, third_id).note_status == "held"
    _sign_in(client, moderator)
    _moderate(client, third_id, "approve")
    assert db.session.get(User, cook.id).feedback_trusted is True


def test_hide_entry_leaves_count_and_survives_delete_and_repost(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    _sign_in(client, moderator)
    assert _moderate(client, entry_id, "hide-entry").status_code == 200
    assert public_feedback_summary(target)["count"] == 0
    assert db.session.get(User, cook.id).feedback_trusted is False

    _sign_in(client, cook)
    client.delete(f"/api/feedback/{target.id}")
    reposted = _post(client, target, stars=5).get_json()["entry"]
    assert reposted["entry_hidden"] is True  # O1
    assert public_feedback_summary(target)["count"] == 0

    _sign_in(client, moderator)
    assert _moderate(client, reposted["id"], "show-again").status_code == 200
    assert public_feedback_summary(target)["count"] == 1


def test_cook_deleted_entry_is_read_only_for_moderators(client, world, moderator):
    _, target = world
    cook, entry_id = _held_entry(client, target, "cook@example.com")
    client.delete(f"/api/feedback/{target.id}")
    _sign_in(client, moderator)
    for action in ("approve", "reject", "hide-entry", "show-again"):
        assert _moderate(client, entry_id, action).status_code == 409


def test_moderation_lists(client, world, moderator):
    author, target = world
    _, held_id = _held_entry(client, target, "held@example.com")
    trusted = _cook_with_copy(target, "trusted@example.com", name="Tess")
    trusted.feedback_trusted = True
    db.session.commit()
    _sign_in(client, trusted)
    published_id = _post(client, target, note="Fine").get_json()["entry"]["id"]
    gone, gone_id = _held_entry(client, target, "gone@example.com")
    client.delete(f"/api/feedback/{target.id}")

    _sign_in(client, moderator)
    lists = client.get("/api/feedback/moderation").get_json()
    assert [row["id"] for row in lists["held"]] == [held_id]
    assert [row["id"] for row in lists["published_without_review"]] == [published_id]
    assert [row["id"] for row in lists["hidden_and_deleted"]] == [gone_id]
    row = lists["held"][0]
    assert row["user"]["email"] == "held@example.com"
    assert row["user"]["account_new"] is False
    assert row["recipe"]["slug"] == target.slug


def test_moderator_can_find_and_hide_approved_and_stars_only_feedback_after_reload(
    client, world, moderator, monkeypatch
):
    _, target = world
    cook, approved_id = _held_entry(client, target, "approved@example.com")
    stars_cook = _cook_with_copy(target, "stars@example.com")
    _sign_in(client, stars_cook)
    stars_id = _post(client, target).get_json()["entry"]["id"]
    other = _recipe(name="Other recipe", slug="other", owner=world[0])
    _copy(other, stars_cook)
    _post(client, other)
    _sign_in(client, moderator)
    assert _moderate(client, approved_id, "approve").status_code == 200
    assert db.session.get(User, cook.id).feedback_trusted is True

    lookup = "/api/feedback/moderation/lookup"
    with client.application.test_client() as reloaded:
        _sign_in(reloaded, moderator)
        lists = reloaded.get("/api/feedback/moderation").get_json()
        assert all(not rows for rows in lists.values())
        monkeypatch.setattr(feedback_bp, "MODERATION_LOOKUP_PAGE_SIZE", 1)
        first = reloaded.get(lookup, query_string={"slug": target.slug})
        assert first.headers["Cache-Control"] == "private, no-store"
        assert first.get_json()["next_before"] == stars_id
        (stars,) = first.get_json()["entries"]
        assert stars["id"] == stars_id and stars["note_status"] is None

        second = reloaded.get(lookup, query_string={"slug": target.slug, "before": stars_id})
        assert second.get_json()["next_before"] is None
        (approved,) = second.get_json()["entries"]
        assert approved["id"] == approved_id and approved["note_status"] == "approved"

        assert _moderate(reloaded, approved["id"], "hide-note").status_code == 200
        assert _moderate(reloaded, stars["id"], "hide-entry").status_code == 200
        assert reloaded.get(lookup, query_string={"slug": target.slug}).get_json() == {
            "entries": [],
            "next_before": None,
        }
        hidden = reloaded.get("/api/feedback/moderation").get_json()["hidden_and_deleted"]
        assert {row["id"] for row in hidden} == {approved_id, stars_id}
    assert db.session.get(User, cook.id).feedback_trusted is False


def test_moderation_lookup_excludes_cook_deleted_rating(client, world, moderator):
    _, target = world
    cook = _cook_with_copy(target, "deleted-rating@example.com")
    _sign_in(client, cook)
    assert _post(client, target).status_code == 201
    assert client.delete(f"/api/feedback/{target.id}").status_code == 200
    _sign_in(client, moderator)
    response = client.get("/api/feedback/moderation/lookup", query_string={"slug": target.slug})
    assert response.get_json() == {"entries": [], "next_before": None}


def test_moderation_lookup_finds_rating_after_its_note_is_rejected(client, world, moderator):
    _, target = world
    _, rejected_id = _held_entry(client, target, "rejected-note@example.com")
    _held_entry(client, target, "held-note@example.com")
    trusted = _cook_with_copy(target, "trusted-note@example.com")
    trusted.feedback_trusted = True
    db.session.commit()
    _sign_in(client, trusted)
    assert _post(client, target, note="Already in a different queue.").status_code == 201

    _sign_in(client, moderator)
    assert _moderate(client, rejected_id, "reject").status_code == 200
    lookup = "/api/feedback/moderation/lookup"
    with client.application.test_client() as reloaded:
        _sign_in(reloaded, moderator)
        (rating,) = reloaded.get(lookup, query_string={"slug": target.slug}).get_json()["entries"]
        assert rating["id"] == rejected_id
        assert rating["note_status"] == "rejected"
        assert rating["note"] is None
        assert _moderate(reloaded, rating["id"], "hide-entry").status_code == 200
        assert reloaded.get(lookup, query_string={"slug": target.slug}).get_json()["entries"] == []


def test_moderation_lookup_requires_moderator_and_valid_query(client, world, moderator):
    _, target = world
    lookup = "/api/feedback/moderation/lookup"
    assert client.get(lookup, query_string={"slug": target.slug}).status_code == 401
    _sign_in(client, world[0])
    assert client.get(lookup, query_string={"slug": target.slug}).status_code == 403
    _sign_in(client, moderator)
    assert client.get(lookup).status_code == 400
    malformed = client.get(lookup, query_string={"slug": target.slug + "\x00"})
    assert malformed.status_code == 400
    assert malformed.get_json()["code"] == "invalid_slug"


@pytest.mark.parametrize("cursor", ["", "abc", "１２", "0", "00000000001", "2147483648"])
def test_moderation_lookup_rejects_invalid_cursor(client, world, moderator, cursor):
    _sign_in(client, moderator)
    response = client.get(
        "/api/feedback/moderation/lookup", query_string={"slug": world[1].slug, "before": cursor}
    )
    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_cursor"


def test_hidden_and_deleted_published_entries_do_not_duplicate_moderation_lists(
    client, world, moderator
):
    _, target = world
    deleted_cook = _cook_with_copy(target, "deleted-trusted@example.com")
    hidden_cook = _cook_with_copy(target, "hidden-trusted@example.com")
    deleted_cook.feedback_trusted = True
    hidden_cook.feedback_trusted = True
    db.session.commit()

    _sign_in(client, deleted_cook)
    deleted_id = _post(client, target, note="Published, then deleted").get_json()["entry"]["id"]
    assert client.delete(f"/api/feedback/{target.id}").status_code == 200

    _sign_in(client, hidden_cook)
    hidden_id = _post(client, target, note="Published, then hidden").get_json()["entry"]["id"]
    _sign_in(client, moderator)
    assert _moderate(client, hidden_id, "hide-entry").status_code == 200

    lists = client.get("/api/feedback/moderation").get_json()
    assert lists["published_without_review"] == []
    assert {row["id"] for row in lists["hidden_and_deleted"]} == {
        deleted_id,
        hidden_id,
    }


# --------------------------------------------------------------------------
# Mail
# --------------------------------------------------------------------------


@pytest.fixture
def fake_gmail(monkeypatch):
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_FROM", "feedback@example.test")
    monkeypatch.setenv("FEEDBACK_MODERATOR_EMAILS", MODERATOR_EMAIL)
    monkeypatch.setenv("FRONTEND_URL", "https://cookbook.example.test/")
    with patch.object(feedback_mail, "_gmail_service") as service:
        yield service


def test_disabled_mail_logs_skip_and_write_succeeds(client, world, caplog):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    with caplog.at_level(logging.INFO, logger="services.feedback_mail"):
        assert _post(client, target, note="Held").status_code == 201
    assert "feedback_moderation_email_skipped" in caplog.text


def test_failed_send_does_not_fail_the_write(client, world, monkeypatch, caplog):
    _, target = world
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_FROM", "feedback@example.test")
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    with (
        patch.object(
            feedback_mail,
            "_gmail_service",
            side_effect=RuntimeError("private provider diagnostics"),
        ),
        caplog.at_level(logging.INFO, logger="services.feedback_mail"),
    ):
        assert _post(client, target, note="Held").status_code == 201
    assert "feedback_moderation_email_failed" in caplog.text
    assert "private provider diagnostics" not in caplog.text


@pytest.mark.parametrize("setting", ["FEEDBACK_MODERATION_EMAIL_FROM", "FEEDBACK_MODERATOR_EMAILS"])
def test_mail_preparation_failure_leaves_note_in_queue(
    client, world, fake_gmail, monkeypatch, caplog, setting
):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    moderator = _user(MODERATOR_EMAIL)
    _sign_in(client, cook)
    with monkeypatch.context() as config:
        config.setenv(setting, "bad@example.test\nsecond@example.test")
        posted = _post(client, target, note="Held")
    assert posted.status_code == 201
    assert posted.get_json()["entry"]["note_status"] == "held"
    fake_gmail.assert_not_called()
    assert "feedback_moderation_email_failed kind=new_note" in caplog.text

    _sign_in(client, moderator)
    queue = client.get("/api/feedback/moderation")
    assert queue.status_code == 200
    assert [row["id"] for row in queue.get_json()["held"]] == [posted.get_json()["entry"]["id"]]


def test_new_held_note_sends_queue_link_once_on_identical_replay(client, world, fake_gmail):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    _sign_in(client, cook)
    note = "Private comment for review"
    posted = _post(client, target, note=note)
    replayed = _post(client, target, note=note)
    assert posted.status_code == 201
    assert replayed.status_code == 200
    assert replayed.get_json()["entry"]["id"] == posted.get_json()["entry"]["id"]

    fake_gmail.assert_called_once_with("feedback@example.test")
    send = fake_gmail.return_value.users.return_value.messages.return_value.send
    send.assert_called_once()
    send.return_value.execute.assert_called_once_with()
    assert send.call_args.kwargs["userId"] == "me"
    raw = send.call_args.kwargs["body"]["raw"]
    message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
    assert message["To"] == MODERATOR_EMAIL
    assert message["From"] == "feedback@example.test"
    assert message["Subject"] == "A recipe note is waiting for review"
    assert "https://cookbook.example.test/moderation" in message.get_content()
    assert target.name in message.get_content()
    assert note not in message.get_content()
    assert cook.email not in message.get_content()


def test_enabled_mail_sends_through_gmail(monkeypatch):
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_ENABLED", "1")
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_FROM", "feedback@example.test")
    monkeypatch.setenv("FEEDBACK_MODERATOR_EMAILS", MODERATOR_EMAIL)
    with patch.object(feedback_mail, "_gmail_service") as service:
        assert feedback_mail.send_held_reminder(2) is True
    send = service.return_value.users.return_value.messages.return_value.send
    assert send.call_args.kwargs["userId"] == "me"
    assert "raw" in send.call_args.kwargs["body"]


@pytest.mark.parametrize(("trusted", "note"), [(False, None), (True, "Published")])
def test_no_mail_for_a_note_that_publishes_or_has_no_note(client, world, trusted, note):
    _, target = world
    cook = _cook_with_copy(target, "cook@example.com")
    cook.feedback_trusted = trusted
    db.session.commit()
    _sign_in(client, cook)
    with patch.object(feedback_mail, "notify_new_held_note") as notify:
        assert _post(client, target, note=note).status_code == 201
    notify.assert_not_called()


def test_reminder_needs_admin_token_and_counts_held(client, world):
    _, target = world
    _held_entry(client, target, "cook@example.com")
    assert client.post("/api/feedback/moderation/reminder").status_code == 403
    with patch.object(feedback_mail, "send_held_reminder", return_value=True) as remind:
        response = client.post(
            "/api/feedback/moderation/reminder",
            headers={"Authorization": "Bearer admin-token"},
        )
    assert response.get_json() == {"held": 1, "sent": True}
    remind.assert_called_once_with(1)


def test_reminder_reports_mail_preparation_failure(client, world, fake_gmail, monkeypatch):
    _, target = world
    _entry(target, _user("cook@example.com"), note="Held", status="held")
    monkeypatch.setenv("FEEDBACK_MODERATION_EMAIL_FROM", "bad@example.test\nsecond@example.test")
    response = client.post(
        "/api/feedback/moderation/reminder",
        headers={"Authorization": "Bearer admin-token"},
    )
    assert response.status_code == 200
    assert response.get_json() == {"held": 1, "sent": False}
    fake_gmail.assert_not_called()


# --------------------------------------------------------------------------
# Public page
# --------------------------------------------------------------------------


def _json_ld(body):
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.S):
        data = json.loads(block)
        if data.get("@type") == "Recipe":
            return data
    raise AssertionError("no Recipe JSON-LD")


def _entry(target, user, stars=5, note=None, status=None, **kw):
    row = RecipeFeedback(
        recipe_id=target.id,
        user_id=user.id,
        stars=stars,
        note=note,
        note_status=status if note else None,
        created_at=kw.pop("created_at", datetime.utcnow()),
        **kw,
    )
    db.session.add(row)
    db.session.commit()
    return row


def _page(client, target):
    response = client.get(f"/r/{target.slug}")
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_no_entries_renders_the_link_line_only(client, world):
    _, target = world
    body = _page(client, target)
    assert "Cooked this? Sign in to add your feedback" in body
    assert f"/?feedback={target.slug}" in body
    assert "Cooked by" not in body
    assert "From the author" not in body
    assert "public-recipe-meta-feedback" not in body
    assert "aggregateRating" not in _json_ld(body)


def test_no_entries_json_ld_is_unchanged(client, world):
    """Regression: a recipe with no entries renders the same JSON-LD as before."""
    from blueprints.public_bp import _canonical_url, _recipe_json_ld, _rendered_image

    _, target = world
    body = _page(client, target)
    with client.application.test_request_context(f"/r/{target.slug}"):
        expected = _recipe_json_ld(
            target,
            _canonical_url("public.show_public_recipe", slug=target.slug),
            _rendered_image(target)[0],
        )
    assert _json_ld(body) == json.loads(json.dumps(expected))


def test_author_only_with_held_note_shows_stars_and_line(client, world):
    author, target = world
    _entry(target, author, stars=4, note="Secret tweak", status="held")
    body = _page(client, target)
    assert "From the author" in body
    assert "The author cooked this." in body
    assert "Secret tweak" not in body
    assert "4 out of 5 stars" in body
    assert "Cooked by" not in body


def test_author_only_with_approved_note_shows_note(client, world):
    author, target = world
    _entry(target, author, stars=5, note="I make this weekly", status="approved")
    body = _page(client, target)
    assert "I make this weekly" in body
    assert "The author cooked this." not in body


def _feedback_section(body):
    start = body.index('id="feedback"')
    return body[start : body.index("</section>", start)]


def test_author_byline_uses_the_author_display_name(client, world, monkeypatch):
    """KAN-434: the site account's entry carries the brand name, never user.name."""
    author, target = world
    _entry(target, author, stars=5)
    monkeypatch.setenv("BRAND_AUTHOR_USER_IDS", str(author.id))
    section = _feedback_section(_page(client, target))
    assert "Tasteslikegood - classic" in section
    assert "Ada Author" not in section


def test_author_byline_is_the_account_name_for_other_authors(client, world, monkeypatch):
    author, target = world
    _entry(target, author, stars=5)
    monkeypatch.setenv("BRAND_AUTHOR_USER_IDS", "")
    section = _feedback_section(_page(client, target))
    assert "Ada Author" in section
    assert "Tasteslikegood - classic" not in section


def test_two_cooks_show_count_and_row_stars_without_an_aggregate(client, world):
    author, target = world
    _entry(target, author, stars=1)
    for index, email in enumerate(["a@example.com", "b@example.com"]):
        _entry(
            target,
            _user(email, name=f"Cook{index} Last"),
            stars=5,
            note="Good",
            status="approved",
        )
    body = _page(client, target)
    assert "Cooked by 2" in body
    assert "average" not in body
    assert "aggregateRating" not in _json_ld(body)
    assert "public-recipe-meta-feedback" in body
    assert "Cook0 · " in body
    assert "From the author" in body
    assert _feedback_section(body).count("5 out of 5 stars") == 2


def test_stars_only_cook_has_a_row_but_author_stays_in_its_own_block(client, world):
    author, target = world
    posted = datetime(2026, 11, 12, 0, 0)
    _entry(target, author, stars=5)
    cook = _user("juniper@example.com", name="Juniper Cook")
    _entry(target, cook, stars=4, created_at=posted)
    body = _page(client, target)
    section = _feedback_section(body)
    rows = section.split('<ul class="public-feedback-rows">')[1].split("</ul>")[0]
    assert rows.count("<li>") == 1
    assert "Juniper · November 2026" in rows
    assert "4 out of 5 stars" in rows
    assert "<blockquote" not in rows
    assert "under review" not in rows and "removed this comment" not in rows
    assert "5 out of 5 stars" not in rows
    assert "Juniper Cook" not in section and "juniper@example.com" not in section
    assert "From the author" in section
    assert "review" not in _json_ld(body)


def test_three_cooks_show_average_and_matching_aggregate_rating(client, world):
    author, target = world
    _entry(target, author, stars=1)  # never in the count or the average
    for email, stars in [
        ("a@example.com", 5),
        ("b@example.com", 4),
        ("c@example.com", 4),
    ]:
        _entry(target, _user(email), stars=stars)
    body = _page(client, target)
    assert "Cooked by 3 people</h2>" in body
    # The action is the panel's last row, not a line under the box.
    panel = body[body.index('id="feedback"') :].split("</section>")[0]
    assert panel.rindex("public-feedback-cta") < panel.rindex("</div>")
    assert "4.3 ★ average from 3 cooks" in body
    rating = _json_ld(body)["aggregateRating"]
    assert rating["ratingValue"] == 4.3
    assert rating["ratingCount"] == 3
    assert rating["bestRating"] == 5


def test_hidden_entry_leaves_count_and_hidden_note_keeps_stars(client, world):
    _, target = world
    _entry(target, _user("a@example.com", name="HiddenCook"), stars=5, entry_hidden=True)
    _entry(target, _user("deleted@example.com", name="DeletedCook"), deleted_at=datetime.utcnow())
    _entry(
        target,
        _user("b@example.com", name="VisibleCook"),
        stars=3,
        note="Hidden text",
        status="hidden",
    )
    section = _feedback_section(_page(client, target))
    assert "Cooked by 1 person</h2>" in section
    assert "VisibleCook · " in section and "3 out of 5 stars" in section
    assert "A moderator removed this comment." in section
    assert "HiddenCook" not in section and "Hidden text" not in section
    assert "DeletedCook" not in section


def test_held_and_rejected_note_text_is_not_shown_but_ratings_are(client, world):
    _, target = world
    _entry(target, _user("a@example.com", name="Hedy"), stars=2, note="Held text", status="held")
    _entry(
        target, _user("b@example.com", name="Rae"), stars=4, note="Rejected text", status="rejected"
    )
    section = _feedback_section(_page(client, target))
    assert "Cooked by 2 people" in section
    assert "Hedy · " in section and "2 out of 5 stars" in section
    assert "Rae · " in section and "4 out of 5 stars" in section
    assert "This comment is still under review." in section
    assert "A moderator removed this comment." in section
    assert "Held text" not in section and "Rejected text" not in section

    markdown = client.get(f"/r/{target.slug}", headers={"Accept": "text/markdown"}).get_data(
        as_text=True
    )
    assert "This comment is still under review." in markdown
    assert "A moderator removed this comment." in markdown
    assert "Held text" not in markdown and "Rejected text" not in markdown


def test_hiding_held_review_removes_row_and_rating(client, world, moderator):
    _, target = world
    _, held = _held_entry(client, target, "held@example.com", note="Held note")
    for i in range(2):
        _entry(target, _user(f"cook-{i}@example.com", name=f"Cook{i}"), stars=3)
    _sign_in(client, moderator)
    queue = client.get("/api/feedback/moderation").get_json()["held"]
    assert held in {entry["id"] for entry in queue}

    summary = public_feedback_summary(target)
    assert summary["count"] == len(summary["cook_rows"]) == 3
    assert summary["average"] == 3.7

    assert _moderate(client, held, "hide-entry").status_code == 200
    summary = public_feedback_summary(target)
    assert summary["count"] == len(summary["cook_rows"]) == 2
    assert summary["average"] is None
    assert {row["name"] for row in summary["cook_rows"]} == {"Cook0", "Cook1"}


def test_note_text_is_escaped(client, world):
    _, target = world
    _entry(
        target,
        _user("a@example.com"),
        note="<script>alert(1)</script>",
        status="approved",
    )
    body = _page(client, target)
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


def test_empty_name_shows_a_cook(client, world):
    _, target = world
    _entry(target, _user("a@example.com", name=""), note="Nice", status="approved")
    assert "A cook · " in _page(client, target)


@pytest.mark.parametrize("count", [50, 51])
def test_fifty_newest_cook_rows_then_the_line(client, world, count):
    _, target = world
    start = datetime.utcnow() - timedelta(days=1)
    for index in range(count):
        _entry(
            target,
            _user(f"c{index}@example.com", name=f"Cook{index:02d}"),
            note=f"note-{index:02d}-text" if index % 2 else None,
            status="approved" if index % 2 else None,
            created_at=start + timedelta(minutes=index),
        )
    section = _feedback_section(_page(client, target))
    assert ("Showing the 50 newest cook ratings." in section) == (count > 50)
    assert f"Cooked by {count} people" in section
    assert section.count("<li>") == 50
    assert ("Cook00 · " in section) == (count == 50)
    assert section.index(f"Cook{count - 1:02d} · ") < section.index(f"Cook{count - 2:02d} · ")
    assert "note-49-text" in section


def test_the_24_hours_apply_to_count_average_cook_rows_and_rating_together(app, world):
    """E4: one age predicate. 23h59m absent from everything; 24h00m present."""
    _, target = world
    created = datetime.utcnow().replace(microsecond=0)
    for email in ["a@example.com", "b@example.com"]:
        _entry(target, _user(email), stars=5)
    newcomer = User(email="new@example.com", name="Nia New", created_at=created)
    db.session.add(newcomer)
    db.session.commit()
    _entry(target, newcomer, stars=2, note="Approved early", status="approved")

    before = public_feedback_summary(target, now=created + timedelta(hours=23, minutes=59))
    assert before["count"] == 2
    assert before["average"] is None
    assert len(before["cook_rows"]) == 2
    assert all(row["text"] is None for row in before["cook_rows"])
    assert all(row["name"] != "Nia" for row in before["cook_rows"])

    at = public_feedback_summary(target, now=created + timedelta(hours=24))
    assert at["count"] == 3
    assert at["average"] == 4.0
    assert len(at["cook_rows"]) == 3
    assert [(row["name"], row["text"]) for row in at["cook_rows"] if row["text"]] == [
        ("Nia", "Approved early")
    ]


def test_authors_wait_the_24_hours_too(app):
    created = datetime(2026, 10, 1, 12, 0, 0)
    author = User(email="author@example.com", name="Ada", created_at=created)
    db.session.add(author)
    db.session.commit()
    target = _recipe(owner=author)
    _entry(target, author, stars=5)
    assert public_feedback_summary(target, now=created + timedelta(hours=1))["author"] is None
    assert public_feedback_summary(target, now=created + timedelta(hours=24))["author"]


def test_summary_failure_renders_the_page_with_the_link_only(client, world):
    _, target = world
    _entry(target, _user("a@example.com"))
    with patch("blueprints.feedback_bp.db.session.query", side_effect=RuntimeError("db")):
        body = _page(client, target)
    assert "Cooked this? Sign in to add your feedback" in body
    assert "Cooked by" not in body


def test_markdown_view_renders_notes_as_literal_text(client, world):
    """R16 and the 2026-10-18 KAN-356 comment: no live Markdown from a note."""
    _, target = world
    note = (
        "# heading **bold** [link](http://x.example) ![img](http://x.example/p.png) "
        "Visit https://evil.example/path spam@evil.example"
    )
    _entry(target, _user("a@example.com"), note=note, status="published")
    response = client.get(f"/r/{target.slug}", headers={"Accept": "text/markdown"})
    assert response.status_code == 200
    markdown = response.get_data(as_text=True)
    assert "[link](http://x.example)" in markdown  # present, but only inside a code span
    line = next(row for row in markdown.splitlines() if "heading" in row)
    assert "`" in line
    code = line[line.index("`") : line.rindex("`") + 1]
    assert "https://evil.example/path" in code
    assert "spam@evil.example" in code
    assert "![img](http://x.example/p.png)" in code
    assert not re.search(r"^#+ heading", markdown, re.M)


def test_markdown_view_includes_a_stars_only_cook_row(client, world):
    _, target = world
    _entry(target, _user("juniper@example.com", name="Juniper Cook"), stars=4)
    response = client.get(f"/r/{target.slug}", headers={"Accept": "text/markdown"})
    assert response.status_code == 200
    markdown = response.get_data(as_text=True)
    assert "Juniper · " in markdown
    assert markdown.count("4 out of 5 stars") == 1
    assert "★★★★☆" not in markdown


# --------------------------------------------------------------------------
# Regression (design T6)
# --------------------------------------------------------------------------


def test_guest_merge_keeps_source_recipe_id(app, world):
    _, target = world
    cook = _user("cook@example.com")
    guest_copy = Recipe(
        id=str(uuid.uuid4()),
        guest_session_id="guest-abc",
        name=target.name,
        source_recipe_id=target.id,
        source_slug=target.slug,
        data={"name": target.name},
    )
    db.session.add(guest_copy)
    db.session.commit()
    _merge_guest_session_into_user(cook, "guest-abc")
    merged = Recipe.query.filter_by(user_id=cook.id).one()
    assert merged.source_recipe_id == target.id
