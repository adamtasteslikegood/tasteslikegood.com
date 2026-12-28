from extensions import db


class RecipeWriteRevision(db.Model):  # type: ignore[name-defined]
    """Owner-scoped write metadata, deliberately independent of hard-deleted recipes."""

    __tablename__ = "recipe_write_revision"

    owner = db.Column(db.String(66), primary_key=True)
    recipe_id = db.Column(db.String(36), primary_key=True)
    revision = db.Column(db.String(36), nullable=True)
    deleted = db.Column(db.Boolean, nullable=False)
