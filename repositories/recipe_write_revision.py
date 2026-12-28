from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import text

from extensions import db
from models import Recipe, RecipeWriteRevision
from repositories.recipe_worker_ops import _apply_recipe_scope


class WriteConflict(Exception):
    def __init__(self, status: int):
        self.status = status


def _lock(recipe_id: str, user_id: int | None, guest: str) -> RecipeWriteRevision:
    """Serialize first use, recovery and writes, even if the recipe does not exist."""
    if not isinstance(recipe_id, str) or not 1 <= len(recipe_id) <= 36 or "\0" in recipe_id:
        raise WriteConflict(400)
    if user_id is None and not guest:
        raise WriteConflict(401)
    owner = f"u:{user_id}" if user_id is not None else f"g:{guest}"
    db.session.execute(
        text(
            "INSERT INTO recipe_write_revision (owner, recipe_id, deleted) "
            "VALUES (:owner, :recipe_id, false) ON CONFLICT (owner, recipe_id) DO NOTHING"
        ),
        {"owner": owner, "recipe_id": recipe_id},
    )
    state: RecipeWriteRevision = (
        RecipeWriteRevision.query.populate_existing()
        .filter_by(owner=owner, recipe_id=recipe_id)
        .with_for_update()
        .one()
    )
    return state


class GuestTransfer(NamedTuple):
    recipe: Recipe
    user_id: int
    source: RecipeWriteRevision
    destination: RecipeWriteRevision

    def adopt(self) -> None:
        self.recipe.user_id = self.user_id
        self.recipe.guest_session_id = None
        if self.source.revision is not None or self.destination.revision is not None:
            self.source.revision = str(uuid4())
            self.destination.revision = str(uuid4())
        self.source.deleted = True
        self.destination.deleted = False


def lock_guest_transfer(recipe_id: str, user_id: int, guest: str) -> GuestTransfer | None:
    """Lock both write scopes before rechecking ownership, in the OAuth merge transaction."""
    source = _lock(recipe_id, None, guest)
    destination = _lock(recipe_id, user_id, guest)
    recipe = (
        Recipe.query.populate_existing()
        .filter_by(id=recipe_id, user_id=None, guest_session_id=guest)
        .with_for_update()
        .first()
    )
    return GuestTransfer(recipe, user_id, source, destination) if recipe is not None else None


def prepare_write(recipe_id: str, user_id: int | None, guest: str) -> dict:
    """Invalidate any uncommitted predecessor and return the committed owner view."""
    state = _lock(recipe_id, user_id, guest)
    recipe = (
        _apply_recipe_scope(
            Recipe.query.populate_existing().filter_by(id=recipe_id), user_id, guest
        )
        .with_for_update()
        .first()
    )
    state.revision = str(uuid4())
    payload = {
        "revision": state.revision,
        "deleted": state.deleted,
        "recipe": recipe.to_dict() if recipe else None,
    }
    db.session.commit()
    return payload


def claim_write(
    recipe_id: str,
    user_id: int | None,
    guest: str,
    *,
    guarded: bool,
    revision: str | None,
    delete: bool = False,
    restore: bool = False,
) -> None:
    """Stage the token consumption in the same transaction as the repository commit."""
    state = _lock(recipe_id, user_id, guest)
    if guarded:
        if not revision or revision != state.revision or (state.deleted and not restore):
            raise WriteConflict(412)
        if (
            restore
            and _apply_recipe_scope(Recipe.query.filter_by(id=recipe_id), user_id, guest).first()
            is not None
        ):
            raise WriteConflict(412)
        state.revision = str(uuid4())
    elif state.revision is not None or revision is not None or restore:
        raise WriteConflict(428)
    state.deleted = delete
