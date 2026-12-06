"""Tests for step sketches on published recipes (KAN-472).

Covers the engine (what a step is, what it is owed, one build, the three-try
limit), the queue after a save, the worker delivery, the recipe page and its
JSON-LD, the image route, and the backfill script. The model is always a fake:
nothing here calls Gemini.
"""

import base64
import io
import json
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from google.genai.errors import ClientError, ServerError
from PIL import Image

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from blueprints import worker_api_bp as worker_module  # noqa: E402
from extensions import cache, db  # noqa: E402
from models.recipe import Recipe  # noqa: E402
from models.recipe_step_image import RecipeStepImage  # noqa: E402
from models.user import User  # noqa: E402
from repositories import db_recipe_repository  # noqa: E402
from scripts import backfill_step_images as backfill  # noqa: E402
from services import public_step_images as public_engine  # noqa: E402
from services import step_images as engine  # noqa: E402
from services.public_seo import _recipe_json_ld  # noqa: E402

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
STEPS = [
    "Cream the softened vegan butter with the sugar until fluffy.",
    "Whisk the flour, baking soda and salt in a second bowl.",
    "Fold in the chocolate chips and bake for 12 minutes.",
]
MARKDOWN = {"Accept": "text/markdown"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.setattr(worker_module, "PUBSUB_AUTH_OPTIONAL", True)
    app = create_app(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        WTF_CSRF_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        cache.clear()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def queue(monkeypatch):
    """Every message the step-sketch engine puts on the queue."""
    published = []
    monkeypatch.setattr(
        engine,
        "publish_message",
        lambda topic, data, timeout=None: published.append((topic, data)) or "m-1",
    )
    return published


def _model_image() -> bytes:
    """What the model returns: a 1200x896 JPEG, as measured on the live API."""
    out = io.BytesIO()
    Image.new("RGB", (1200, 896), (240, 236, 224)).save(out, format="JPEG")
    return out.getvalue()


def _response(image_bytes):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=image_bytes))
    content = SimpleNamespace(parts=[part] if image_bytes else [])
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=content, finish_reason=None)],
        prompt_feedback=None,
    )


CLEAN = {"writing": False, "animal_product": False}


class FakeModel:
    """Stands in for the Gemini client: the image model and the text model that checks it.

    ``fails`` maps a phrase in a step to what drawing it does: an exception, or
    the bytes returned. ``verdicts`` maps a phrase to what the check says about
    that step's sketch: a list is used up one answer per check.
    """

    def __init__(self, fails=None, verdicts=None):
        self.fails = fails or {}
        self.verdicts = verdicts or {}
        self.calls = []
        self.checks = []
        self.models = self
        self._drawing = ""

    def generate_content(self, model, contents, config):
        if isinstance(contents, list):
            return self._check(model, contents, config)
        self.calls.append(SimpleNamespace(model=model, prompt=contents, config=config))
        self._drawing = contents
        for phrase, outcome in self.fails.items():
            if phrase in contents:
                if isinstance(outcome, Exception):
                    raise outcome
                return _response(outcome)
        return _response(_model_image())

    def _check(self, model, contents, config):
        self.checks.append(SimpleNamespace(model=model, contents=contents, config=config))
        verdict = CLEAN
        for phrase, outcome in self.verdicts.items():
            if phrase in self._drawing:
                verdict = outcome.pop(0) if isinstance(outcome, list) and outcome else outcome
                verdict = CLEAN if verdict == [] else verdict
        if isinstance(verdict, Exception):
            raise verdict
        return SimpleNamespace(text=verdict if isinstance(verdict, str) else json.dumps(verdict))


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(engine, "get_genai_client", lambda _credentials: fake)
    return fake


def _recipe(steps=STEPS, *, is_public=True, slug=None, name="Classic Vegan Cookies"):
    recipe = Recipe(
        id=str(uuid.uuid4()),
        name=name,
        slug=slug or f"r-{uuid.uuid4().hex[:8]}",
        is_public=is_public,
        data={
            "name": name,
            "description": "Soft vegan cookies.",
            "ingredients": {
                "dough": [{"name": "Vegan butter", "amount": 1, "units": "cup"}],
                "dry": [{"name": "All-purpose flour", "amount": 2, "units": "cups"}],
            },
            "instructions": list(steps),
        },
    )
    db.session.add(recipe)
    db.session.commit()
    return recipe


def _rows(recipe):
    return {
        row.step_hash: row for row in RecipeStepImage.query.filter_by(recipe_id=recipe.id).all()
    }


def _row(recipe, text):
    return _rows(recipe).get(engine.step_hash(text))


def _push(client, recipe_id):
    message = json.dumps({"recipe_id": recipe_id, "job": engine.STEP_IMAGES_JOB})
    data = base64.b64encode(message.encode()).decode()
    return client.post("/api/worker/metadata", json={"message": {"data": data}})


def _json_ld(body):
    for match in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', body, re.S):
        parsed = json.loads(match.group(1))
        if parsed.get("@type") == "Recipe":
            return parsed
    raise AssertionError("no Recipe JSON-LD on the page")


def _step_items(body):
    return re.findall(r'<li class="public-recipe-step" id="step-(\d+)">(.*?)</li>', body, re.S)


# ── Setting ──────────────────────────────────────────────────────────────────


def test_step_image_model_setting_defaults_to_the_ga_lite_model_and_reads_the_env():
    import subprocess

    def setting(env):
        code = "import config; print(config.STEP_IMAGE_MODEL, config.IMAGE_MODEL)"
        clean = {"PATH": "/usr/bin:/bin", **env}
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(MIGRATIONS.parent),
            env=clean,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()

    assert setting({}) == ["gemini-3.1-flash-lite-image", "gemini-nano-banana-2.1"]
    assert setting({"GEMINI_STEP_IMAGE_MODEL": ""})[0] == "gemini-3.1-flash-lite-image"
    # Its own setting: changing it leaves the hero-photo model alone.
    assert setting({"GEMINI_STEP_IMAGE_MODEL": "some-other-image-model"}) == [
        "some-other-image-model",
        "gemini-nano-banana-2.1",
    ]


def test_step_image_model_is_not_a_preview_model():
    assert "preview" not in engine.STEP_IMAGE_MODEL
    assert engine.STEP_IMAGE_MODEL != "gemini-2.5-flash-image"


# ── Migration ────────────────────────────────────────────────────────────────


def test_step_image_migration_follows_the_cuisine_migration_and_leaves_one_head():
    scripts = ScriptDirectory(str(MIGRATIONS))
    revision = next(
        script for script in scripts.walk_revisions() if "recipe_step_image" in script.path
    )

    assert revision.down_revision == "a7c3e9d1b5f2"
    assert len(scripts.get_heads()) == 1


def test_step_image_migration_creates_the_table_and_downgrade_drops_it(tmp_path):
    engine_ = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    with engine_.begin() as conn:
        conn.execute(sa.text("CREATE TABLE recipe (id VARCHAR(36) PRIMARY KEY)"))
    scripts = ScriptDirectory(str(MIGRATIONS))
    migration = next(
        script for script in scripts.walk_revisions() if "recipe_step_image" in script.path
    ).module

    with engine_.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
    inspector = sa.inspect(engine_)
    columns = {column["name"]: column for column in inspector.get_columns("recipe_step_image")}
    assert set(columns) == {
        column.name for column in RecipeStepImage.__table__.columns
    }, "the migration and the model must describe the same table"
    assert columns["version"]["nullable"] is True
    assert columns["attempts"]["nullable"] is False
    uniques = inspector.get_unique_constraints("recipe_step_image")
    assert [unique["column_names"] for unique in uniques] == [["recipe_id", "step_hash"]]

    with engine_.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()
    assert "recipe_step_image" not in sa.inspect(engine_).get_table_names()


# ── What a step is, and the prompt ───────────────────────────────────────────


def test_step_image_far_taller_than_wide_is_refused_before_it_is_resized():
    """A sliver a few pixels wide would become an enormous image at sketch width."""
    out = io.BytesIO()
    Image.new("RGB", (2, 80_000), "white").save(out, format="PNG")

    with pytest.raises(engine.SketchFailed, match="could not be read"):
        engine._to_jpeg(out.getvalue())


def test_step_image_identity_is_the_step_text_whatever_its_spacing():
    assert engine.step_hash("Whisk  the flour.\n") == engine.step_hash(" Whisk the flour.")
    assert engine.step_hash("Whisk the flour.") != engine.step_hash("Whisk the sugar.")


def test_step_image_prompt_says_the_recipe_is_vegan_and_names_its_ingredients():
    prompt = engine.sketch_prompt(
        "Vegan Seitan Fried Chicken and Waffles",
        ["Vital wheat gluten", "Vegan butter", "Plant milk"],
        3,
        11,
        "Tear the dough into 'chicken' sized pieces and steam them.",
    )

    assert "step 3: Tear the dough into 'chicken' sized pieces" in prompt
    assert "Vital wheat gluten, Vegan butter, Plant milk" in prompt
    lowered = prompt.lower()
    assert "vegan recipe for vegan seitan fried chicken and waffles" in lowered
    assert "vegan cookbook" in lowered
    assert "every ingredient is made from plants" in lowered
    # The words a vegan recipe borrows are read as the plant-based version...
    borrowed_words = lowered.split("where the step", 1)[1].split("it means the vegan version")[0]
    for borrowed in ("butter", "milk", "cheese", "egg", "honey", "chicken", "bacon", "meat"):
        assert borrowed in borrowed_words
    # ...drawn as what it is made of, not as a lookalike of what it replaces...
    assert "not as a lookalike of the meat, egg or dairy food it replaces" in lowered
    assert "never the thing it is compared to" in lowered
    # ...and the animal products themselves are ruled out by name.
    never = lowered.split("never draw", 1)[1]
    for banned in ("animal", "bone", "meat", "poultry", "fish", "seafood", "egg", "eggshell"):
        assert banned in never
    assert "nothing may look like raw meat" in lowered


def test_step_image_prompt_asks_for_a_wordless_scene_of_this_step_only():
    prompt = engine.sketch_prompt("Vegan Chili", ["Beans", "Onion"], 2, 7, "Fry the onion.")
    lowered = prompt.lower()

    assert "no writing of any kind" in lowered
    for banned in ("caption", "step number", "letters", "numerals", "labels", "watermarks"):
        assert banned in lowered.split("no writing of any kind", 1)[1]
    # The step's number is context, never a "Step 2 of 7:" heading the model letters in.
    assert "step 2 of 7" not in lowered
    # The ingredient list is a glossary, not a still life to arrange around the step.
    assert "for reference only" in lowered and "do not lay them out as props" in lowered
    assert "leave out ingredients and dishes that belong to other steps" in lowered


def test_step_image_prompt_bounds_what_it_takes_from_the_recipe():
    prompt = engine.sketch_prompt("N" * 500, [], 1, 1, "word " * 500)

    assert "N" * 201 not in prompt
    assert "word " * 121 not in prompt
    assert len(prompt) < 3200
    assert "For reference only" not in prompt


# ── One build ────────────────────────────────────────────────────────────────


def test_step_image_build_draws_every_step_with_the_step_model(app, model):
    recipe = _recipe()

    result = engine.build_step_images(recipe)

    assert (result.drawn, result.failed, result.unfinished) == (3, 0, False)
    assert engine.missing_steps(recipe) == []
    assert {call.model for call in model.calls} == {engine.STEP_IMAGE_MODEL}
    assert len(model.calls) == 3
    config = model.calls[0].config
    assert config.response_modalities == ["IMAGE"]
    assert config.image_config.aspect_ratio == "4:3"
    # Bounded far below the client's nine-minute default.
    assert config.http_options.timeout == engine.MODEL_TIMEOUT_MS <= 60_000
    row = _row(recipe, STEPS[0])
    assert re.fullmatch(r"[0-9a-f]{32}", row.version)
    assert (row.width, row.height) == (800, 597)
    assert row.model == engine.STEP_IMAGE_MODEL
    assert row.attempts == 1 and row.last_error is None
    # Stored as a JPEG, the format Google accepts for HowToStep.image (not
    # WebP), resized down from the model's 1200 px original.
    assert row.image_data[:3] == b"\xff\xd8\xff"
    assert len(row.image_data) < len(_model_image())


def test_step_image_build_does_nothing_when_no_step_is_owed(app, model):
    recipe = _recipe()
    engine.build_step_images(recipe)
    model.calls.clear()

    result = engine.build_step_images(recipe)

    assert (result.drawn, result.failed) == (0, 0)
    assert model.calls == []


def test_step_image_failure_on_one_step_leaves_the_other_steps_theirs(app, model):
    recipe = _recipe()
    model.fails = {"Whisk the flour": ServerError(503, {"error": {"message": "overloaded"}})}

    result = engine.build_step_images(recipe)

    assert (result.drawn, result.failed) == (2, 1)
    missing = engine.missing_steps(recipe)
    assert [(step.position, step.owed) for step in missing] == [(2, True)]
    assert missing[0].reason == "1 failed attempt, last: the model call failed (503): overloaded"
    failed_row = _row(recipe, STEPS[1])
    assert failed_row.version is None and failed_row.image_data is None
    assert _row(recipe, STEPS[0]).version and _row(recipe, STEPS[2]).version


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (None, "the model returned no image"),
        (b"not an image", "the model's image could not be read"),
        (ClientError(400, {"error": {"message": "prompt rejected"}}), "prompt rejected"),
    ],
)
def test_step_image_failure_reasons_are_recorded(app, model, outcome, reason):
    recipe = _recipe(STEPS[:1])
    model.fails = {"Cream the softened": outcome}

    engine.build_step_images(recipe)

    assert reason in _row(recipe, STEPS[0]).last_error
    assert reason in engine.missing_steps(recipe)[0].reason


def test_step_image_gets_three_tries_and_then_is_left_as_text(app, model):
    recipe = _recipe(STEPS[:2])
    model.fails = {"Whisk the flour": None}

    for _ in range(5):
        engine.build_step_images(recipe)

    whisk_calls = [call for call in model.calls if "Whisk the flour" in call.prompt]
    assert len(whisk_calls) == engine.MAX_ATTEMPTS == 3
    assert engine.owed_steps(recipe) == []
    (missing,) = engine.missing_steps(recipe)
    assert missing.position == 2 and missing.owed is False
    assert missing.reason.startswith("3 failed attempts, last: the model returned no image")


def test_step_image_for_an_edited_step_is_owed_again_and_the_old_one_is_not_shown(app, model):
    recipe = _recipe()
    engine.build_step_images(recipe)

    recipe.data = {**recipe.data, "instructions": [STEPS[0], "Whisk the oat flour.", STEPS[2]]}
    db.session.commit()

    assert [step.position for step in engine.owed_steps(recipe)] == [2]
    with app.test_request_context("/"):
        sketches = public_engine.step_sketches(recipe, engine.recipe_steps(recipe))
    assert [sketch is not None for sketch in sketches] == [True, False, True]


def test_step_image_follows_its_step_when_the_steps_are_reordered(app, model):
    recipe = _recipe()
    engine.build_step_images(recipe)
    first = _row(recipe, STEPS[0]).version

    recipe.data = {**recipe.data, "instructions": [STEPS[2], STEPS[0], STEPS[1]]}
    db.session.commit()

    assert engine.missing_steps(recipe) == []
    with app.test_request_context("/"):
        sketches = public_engine.step_sketches(recipe, engine.recipe_steps(recipe))
    assert f"step={first}" in sketches[1]["src"]
    assert sketches[1]["alt"].startswith("Sketch of step 2: ")


def test_step_image_past_the_step_limit_is_reported_not_drawn(app, model, monkeypatch):
    monkeypatch.setattr(engine, "MAX_STEPS", 2)
    recipe = _recipe()

    engine.build_step_images(recipe)

    assert len(model.calls) == 2
    (missing,) = engine.missing_steps(recipe)
    assert (missing.position, missing.owed) == (3, False)
    assert missing.reason == "beyond the first 2 steps"


def test_step_image_for_a_repeated_sentence_is_drawn_once(app, model):
    recipe = _recipe(["Stir well.", "Add the beans.", "Stir well."])

    result = engine.build_step_images(recipe)

    assert result.drawn == 2 and len(model.calls) == 2
    assert engine.missing_steps(recipe) == []


@pytest.mark.parametrize(
    ("error", "retry"),
    [
        (ClientError(429, {"error": {"message": "quota"}}), True),
        (ClientError(403, {"error": {"message": "key not allowed"}}), False),
        (ClientError(404, {"error": {"message": "no such model"}}), False),
        (ClientError(400, {"error": {"message": "API key not valid."}}), False),
    ],
)
def test_step_image_build_stops_without_counting_a_try_when_nothing_can_be_drawn(
    app, model, error, retry
):
    recipe = _recipe()
    model.fails = {"Cream the softened": error}

    with pytest.raises(engine.StepImagesUnavailable) as stopped:
        engine.build_step_images(recipe)

    assert stopped.value.retry is retry
    assert len(model.calls) == 1
    assert _rows(recipe) == {}
    # The claim is released: the next build is not turned away as busy.
    model.fails = {}
    assert engine.build_step_images(recipe).drawn == 3


def test_step_image_build_without_credentials_is_unavailable(app, monkeypatch):
    monkeypatch.setattr(engine, "get_genai_client", lambda _credentials: None)

    with pytest.raises(engine.StepImagesUnavailable) as stopped:
        engine.build_step_images(_recipe())

    assert stopped.value.retry is False


def test_step_image_build_is_refused_while_another_holds_the_recipe(app, model, monkeypatch):
    recipe = _recipe()
    monkeypatch.setattr(engine, "safe_add", lambda _key, _value, timeout=None: False)

    with pytest.raises(engine.StepImagesBusy):
        engine.build_step_images(recipe)

    assert model.calls == []


def test_step_image_build_stops_starting_sketches_when_its_time_is_up(app, model):
    recipe = _recipe()

    result = engine.build_step_images(recipe, budget_seconds=-1)

    assert result.unfinished is True and result.drawn == 0
    assert model.calls == []


def test_step_image_model_calls_hold_no_database_connection(app, model, monkeypatch):
    recipe = _recipe(STEPS[:2])
    in_transaction = []
    real = model.generate_content

    def generate(model, contents, config):
        in_transaction.append(db.session().in_transaction())
        return real(model, contents, config)

    monkeypatch.setattr(model, "generate_content", generate)

    engine.build_step_images(recipe)

    # Two steps, a drawing call and a checking call each. Neither the read
    # before the first nor the write between steps is left open.
    assert in_transaction == [False] * 4


def test_step_image_is_checked_by_the_text_model_before_it_is_stored(app, model):
    recipe = _recipe(STEPS[:1])

    engine.build_step_images(recipe)

    (check,) = model.checks
    assert check.model == engine.DEFAULT_MODEL != engine.STEP_IMAGE_MODEL
    image, question = check.contents
    # It is shown the sketch as it will be stored and served.
    assert image.inline_data.mime_type == "image/jpeg"
    assert image.inline_data.data == _row(recipe, STEPS[0]).image_data
    assert question == engine._CHECK_PROMPT
    assert check.config.http_options.timeout == engine.MODEL_TIMEOUT_MS


def test_step_image_check_asks_about_writing_and_animal_products_but_not_stand_ins():
    lowered = engine._CHECK_PROMPT.lower()

    assert '"writing": true or false' in lowered and '"animal_product": true or false' in lowered
    for seen in ("captions", "step numbers", "ingredient names", "numerals"):
        assert seen in lowered
    for banned in ("an animal", "a bone", "fish", "egg", "eggshell", "raw meat"):
        assert banned in lowered
    # A block of vegan butter looks like butter: resemblance alone is not a finding.
    allowed = lowered.split("do not count foods", 1)[1]
    for stand_in in ("vegan butter", "plant milk", "vegan cheese", "burger patty", "tempeh"):
        assert stand_in in allowed


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [
        ({"writing": True, "animal_product": False}, "the sketch had writing in it"),
        ({"writing": False, "animal_product": True}, "the sketch showed an animal product"),
        ({"writing": True, "animal_product": True}, "the sketch showed an animal product"),
        # Anything but a clear answer keeps the sketch off the page.
        ("", "the sketch could not be checked"),
        ("I think it looks fine.", "the sketch could not be checked"),
        ({"writing": False}, "the sketch could not be checked"),
        ({"writing": "no", "animal_product": "no"}, "the sketch could not be checked"),
        ("[true, false]", "the sketch could not be checked"),
    ],
)
def test_step_image_that_fails_its_check_is_a_failed_try_and_is_never_stored(
    app, model, monkeypatch, verdict, reason
):
    recipe = _recipe(STEPS[:2])
    model.verdicts = {"Whisk the flour": verdict}
    monkeypatch.setattr(engine, "GCS_BUCKET_NAME", "bucket")
    uploads = []
    monkeypatch.setattr(
        engine.gcs_service,
        "upload_step_image",
        lambda bucket, recipe_id, version, data: uploads.append(version) or True,
    )

    result = engine.build_step_images(recipe)

    assert (result.drawn, result.failed) == (1, 1)
    row = _row(recipe, STEPS[1])
    assert row.version is None and row.attempts == 1
    assert row.last_error == reason
    assert uploads == [_row(recipe, STEPS[0]).version], "only the clean sketch reached the bucket"
    with app.test_request_context("/"):
        sketches = public_engine.step_sketches(recipe, engine.recipe_steps(recipe))
    assert [sketch is not None for sketch in sketches] == [True, False]


def test_step_image_that_failed_its_check_is_drawn_again_on_the_next_try(app, model):
    recipe = _recipe(STEPS[:1])
    model.verdicts = {"Cream the softened": [{"writing": True, "animal_product": False}]}

    assert engine.build_step_images(recipe).failed == 1
    assert engine.build_step_images(recipe).drawn == 1

    row = _row(recipe, STEPS[0])
    assert row.version and row.attempts == 2 and row.last_error is None
    assert len(model.calls) == 2 and len(model.checks) == 2


def test_step_image_check_that_cannot_run_stops_the_build_without_counting_a_try(app, model):
    recipe = _recipe()
    model.verdicts = {"Cream the softened": ClientError(429, {"error": {"message": "quota"}})}

    with pytest.raises(engine.StepImagesUnavailable) as stopped:
        engine.build_step_images(recipe)

    assert stopped.value.retry is True
    assert _rows(recipe) == {}


def test_step_image_check_that_errors_is_a_failed_try(app, model):
    recipe = _recipe(STEPS[:1])
    model.verdicts = {"Cream the softened": ServerError(503, {"error": {"message": "busy"}})}

    engine.build_step_images(recipe)

    assert _row(recipe, STEPS[0]).version is None
    assert _row(recipe, STEPS[0]).last_error == "the model call failed (503): busy"


def test_step_image_goes_to_the_bucket_when_one_is_configured(app, model, monkeypatch):
    stored = {}
    monkeypatch.setattr(engine, "GCS_BUCKET_NAME", "bucket")
    monkeypatch.setattr(public_engine, "GCS_BUCKET_NAME", "bucket")
    monkeypatch.setattr(
        engine.gcs_service,
        "upload_step_image",
        lambda bucket, recipe_id, version, data: stored.update({(recipe_id, version): data})
        or True,
    )
    monkeypatch.setattr(
        public_engine.gcs_service,
        "download_step_image",
        lambda bucket, recipe_id, version: stored.get((recipe_id, version)),
    )
    recipe = _recipe(STEPS[:1])

    engine.build_step_images(recipe)

    row = _row(recipe, STEPS[0])
    assert row.image_data is None
    assert stored[(recipe.id, row.version)][:3] == b"\xff\xd8\xff"
    response = app.test_client().get(f"/api/recipes/{recipe.id}/image?step={row.version}")
    assert response.status_code == 200 and response.mimetype == "image/jpeg"


def test_step_image_that_cannot_be_stored_is_a_failed_try(app, model, monkeypatch):
    monkeypatch.setattr(engine, "GCS_BUCKET_NAME", "bucket")
    monkeypatch.setattr(engine.gcs_service, "upload_step_image", lambda *_args: False)
    recipe = _recipe(STEPS[:1])

    result = engine.build_step_images(recipe)

    assert (result.drawn, result.failed) == (0, 1)
    assert _row(recipe, STEPS[0]).last_error == "the sketch could not be stored"


def test_gcs_step_image_objects_are_named_by_recipe_and_version(monkeypatch):
    from services import gcs_service

    class Blob:
        def __init__(self, name):
            self.name = name

        def upload_from_string(self, data, content_type=None):
            uploads.append((self.name, data, content_type))

        def download_as_bytes(self, single_shot_download=False):
            return b"jpeg"

        def delete(self):
            deleted.append(self.name)

    uploads, deleted = [], []
    monkeypatch.setattr(gcs_service, "_init_gcs", lambda _bucket: True)
    monkeypatch.setattr(gcs_service, "_bucket", SimpleNamespace(blob=Blob))

    assert gcs_service.upload_step_image("b", "r1", "v1", b"jpeg") is True
    assert uploads == [("step-images/r1/v1.jpg", b"jpeg", "image/jpeg")]
    assert gcs_service.download_step_image("b", "r1", "v1") == b"jpeg"
    assert gcs_service.delete_step_image("b", "r1", "v1") is True
    assert deleted == ["step-images/r1/v1.jpg"]


def test_deleting_a_recipe_deletes_its_step_image_rows(app, model):
    recipe = _recipe()
    engine.build_step_images(recipe)

    db.session.delete(db.session.get(Recipe, recipe.id))
    db.session.commit()

    assert RecipeStepImage.query.count() == 0


# ── Publishing: the queue after a save ───────────────────────────────────────


@pytest.fixture
def author(app):
    user = User(email="owner@example.com", name="Owner")
    db.session.add(user)
    db.session.commit()
    return user


def _generated(author, mark_generated, steps=STEPS, recipe_id="r-1"):
    """A finished generated recipe, private, as the worker leaves it."""
    row = db_recipe_repository.create_recipe(
        {"id": recipe_id, "name": "Chili", "instructions": list(steps)}, user_id=author.id
    )
    assert row is not None
    return mark_generated(recipe_id)


def test_step_image_build_is_queued_when_a_recipe_is_published(app, author, mark_generated, queue):
    _generated(author, mark_generated)
    assert queue == [], "a private recipe is owed no sketches"

    published = db_recipe_repository.update_recipe("r-1", {"is_public": True}, user_id=author.id)

    assert published.is_public is True
    assert queue == [("recipe-metadata", {"recipe_id": "r-1", "job": "step_images"})]


def test_step_image_queue_is_throttled_until_a_step_changes(app, author, mark_generated, queue):
    _generated(author, mark_generated)
    db_recipe_repository.update_recipe("r-1", {"is_public": True}, user_id=author.id)
    db_recipe_repository.update_recipe("r-1", {"notes": "Good cold."}, user_id=author.id)
    assert len(queue) == 1

    # A generated recipe's text is locked to client writes (KAN-329), so a step
    # only changes server-side; the next save then finds a step owed a sketch.
    row = db.session.get(Recipe, "r-1")
    row.data = {**row.data, "instructions": [*STEPS, "Serve warm."]}
    db.session.commit()
    db_recipe_repository.update_recipe("r-1", {"notes": "Better warm."}, user_id=author.id)

    assert len(queue) == 2


def test_step_image_queue_is_quiet_once_every_step_has_a_sketch(
    app, author, mark_generated, queue, model
):
    _generated(author, mark_generated)
    db_recipe_repository.update_recipe("r-1", {"is_public": True}, user_id=author.id)
    engine.build_step_images(db.session.get(Recipe, "r-1"))
    cache.clear()
    queue.clear()

    db_recipe_repository.update_recipe("r-1", {"notes": "Good cold."}, user_id=author.id)

    assert queue == []


def test_publication_does_not_wait_on_or_fail_with_step_images(
    app, author, mark_generated, monkeypatch, model
):
    """Publishing only queues: no model call, and a dead queue changes nothing."""
    _generated(author, mark_generated)
    backoffs = []

    def dead_queue(topic, data, timeout=None):
        # Bounded: a save never waits out the publisher's own retry deadline.
        assert timeout == engine.QUEUE_PUBLISH_TIMEOUT_SECONDS <= 2
        raise RuntimeError("pubsub is down")

    monkeypatch.setattr(engine, "publish_message", dead_queue)
    monkeypatch.setattr(engine, "safe_set", lambda _k, _v, timeout=None: backoffs.append(timeout))
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = author.id

    response = client.put("/api/recipes/r-1", json={"is_public": True})

    assert response.status_code == 200
    assert response.json["is_public"] is True
    assert db.session.get(Recipe, "r-1").is_public is True
    assert model.calls == [], "publishing must never draw a sketch itself"
    # The next save may try again after a short backoff, not the whole window.
    assert backoffs == [engine.QUEUE_FAILED_BACKOFF_SECONDS]


def test_publication_survives_a_step_image_check_that_raises(
    app, author, mark_generated, monkeypatch
):
    _generated(author, mark_generated)
    monkeypatch.setattr(
        engine, "owed_steps", lambda _recipe: (_ for _ in ()).throw(RuntimeError("table gone"))
    )

    published = db_recipe_repository.update_recipe("r-1", {"is_public": True}, user_id=author.id)

    assert published is not None and published.is_public is True


def test_step_image_queue_is_skipped_when_the_cache_cannot_throttle(
    app, author, mark_generated, queue, monkeypatch
):
    _generated(author, mark_generated)
    monkeypatch.setattr(engine, "safe_add", lambda _key, _value, timeout=None: False)

    db_recipe_repository.update_recipe("r-1", {"is_public": True}, user_id=author.id)

    assert queue == []


# ── The worker delivery ──────────────────────────────────────────────────────


def test_worker_draws_step_images_for_a_public_recipe_and_acknowledges(app, client, model):
    recipe = _recipe()

    response = _push(client, recipe.id)

    assert (response.status_code, response.json) == (200, {"status": "ok"})
    assert engine.missing_steps(recipe) == []


def test_worker_draws_no_step_images_for_a_private_or_missing_recipe(app, client, model):
    private = _recipe(is_public=False)

    assert _push(client, private.id).status_code == 200
    assert _push(client, "no-such-recipe").status_code == 200
    assert model.calls == [] and RecipeStepImage.query.count() == 0


def test_worker_step_image_job_does_not_run_the_metadata_build(app, client, model, monkeypatch):
    from services import recipe_metadata

    recipe = _recipe()
    monkeypatch.setattr(
        recipe_metadata,
        "build_metadata",
        lambda *_args, **_kwargs: pytest.fail("a sketch job must not build metadata"),
    )

    assert _push(client, recipe.id).status_code == 200


def test_worker_asks_for_redelivery_while_a_failed_step_image_has_a_try_left(app, client, model):
    recipe = _recipe()
    model.fails = {"Whisk the flour": None}

    statuses = [_push(client, recipe.id).status_code for _ in range(4)]

    # Tries one, two and three; then the step is out of tries and the message is done.
    assert statuses == [500, 500, 200, 200]
    assert len([call for call in model.calls if "Whisk the flour" in call.prompt]) == 3
    assert [step.position for step in engine.missing_steps(recipe)] == [2]


@pytest.mark.parametrize(("code", "status"), [(429, 500), (403, 200), (404, 200)])
def test_worker_step_image_answer_when_nothing_can_be_drawn(app, client, model, code, status):
    recipe = _recipe()
    model.fails = {"Cream the softened": ClientError(code, {"error": {"message": "no"}})}

    assert _push(client, recipe.id).status_code == status
    assert _rows(recipe) == {}


def test_worker_asks_for_step_image_redelivery_when_the_recipe_is_claimed(
    app, client, model, monkeypatch
):
    recipe = _recipe()
    monkeypatch.setattr(engine, "safe_add", lambda _key, _value, timeout=None: False)

    assert _push(client, recipe.id).status_code == 503


def test_worker_hands_unfinished_step_images_to_a_fresh_message(
    app, client, model, queue, monkeypatch
):
    recipe = _recipe()
    monkeypatch.setattr(engine, "BUILD_BUDGET_SECONDS", -1)
    real_build = engine.build_step_images
    monkeypatch.setattr(
        engine, "build_step_images", lambda recipe: real_build(recipe, budget_seconds=-1)
    )

    response = _push(client, recipe.id)

    assert response.status_code == 200
    assert queue == [("recipe-metadata", {"recipe_id": recipe.id, "job": "step_images"})]


def test_worker_asks_for_redelivery_when_a_step_image_build_breaks(app, client, model, monkeypatch):
    recipe = _recipe()
    monkeypatch.setattr(
        engine, "_record", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db down"))
    )

    assert _push(client, recipe.id).status_code == 500


# ── The page and its JSON-LD ─────────────────────────────────────────────────


def test_step_image_failure_publishes_the_recipe_and_omits_only_that_steps_image(
    app, author, mark_generated, queue, model
):
    """The charter's case, end to end: publish, one step fails, the page and JSON-LD agree."""
    _generated(author, mark_generated)
    model.fails = {"Whisk the flour": ServerError(500, {"error": {"message": "boom"}})}
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = author.id

    published = client.put("/api/recipes/r-1", json={"is_public": True})
    assert published.status_code == 200 and published.json["is_public"] is True
    slug = published.json["slug"]
    (message,) = queue
    assert _push(client, message[1]["recipe_id"]).status_code == 500

    page = app.test_client().get(f"/r/{slug}")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    steps = _json_ld(body)["recipeInstructions"]
    assert [step["position"] for step in steps] == [1, 2, 3]
    assert "image" not in steps[1]
    for step in (steps[0], steps[2]):
        assert re.fullmatch(
            r"http://localhost/api/recipes/r-1/image\?step=[0-9a-f]{32}", step["image"]
        )
    assert steps[0]["image"] != steps[2]["image"]
    # Every step keeps its text, name and anchor, sketch or not.
    assert [step["text"] for step in steps] == STEPS
    assert [step["url"] for step in steps] == [
        f"http://localhost/r/{slug}#step-{n}" for n in (1, 2, 3)
    ]

    items = _step_items(body)
    assert [number for number, _ in items] == ["1", "2", "3"]
    assert "<details" not in items[1][1] and "<img" not in items[1][1]
    assert "Whisk the flour" in items[1][1]
    for position, (_, html) in ((1, items[0]), (3, items[2])):
        assert '<details class="public-step-sketch">' in html, "collapsed: no open attribute"
        image = re.search(r"<img\s[^>]*>", html, re.S).group(0)
        src = re.search(r'src="([^"]+)"', image).group(1).replace("&amp;", "&")
        assert src == steps[position - 1]["image"].removeprefix("http://localhost")
        assert 'loading="lazy"' in image
        assert 'width="800"' in image and 'height="597"' in image
        assert f'alt="Sketch of step {position}: ' in image
        assert 'data-pin-nopin="true"' in image
        sketch = app.test_client().get(src)
        assert sketch.status_code == 200 and sketch.mimetype == "image/jpeg"
    assert "placeholder" not in body.lower()


def test_page_without_step_images_is_text_only_and_draws_nothing(app, client, model, queue):
    recipe = _recipe(slug="plain-cookies")

    body = client.get("/r/plain-cookies").get_data(as_text=True)

    assert model.calls == [], "a page view must never draw a sketch"
    assert queue == [], "a page view must never queue one either"
    assert RecipeStepImage.query.filter_by(recipe_id=recipe.id).count() == 0
    assert "public-step-sketch" not in body
    assert all("image" not in step for step in _json_ld(body)["recipeInstructions"])
    assert [number for number, _ in _step_items(body)] == ["1", "2", "3"]


def test_page_step_image_control_is_a_closed_details_with_show_and_hide_labels(app, client, model):
    recipe = _recipe(slug="sketched-cookies")
    engine.build_step_images(recipe)

    body = client.get("/r/sketched-cookies").get_data(as_text=True)

    items = _step_items(body)
    assert len(items) == 3
    for number, html in items:
        assert html.count("<details") == 1 and "<details open" not in html
        summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
        assert "Show sketch" in summary and "Hide sketch" in summary
        assert f"for step {number}" in summary
        # The image is in the server-rendered HTML with a real src, not a data attribute.
        assert re.search(r'<img\s+src="/api/recipes/[^"]+/image\?step=[0-9a-f]{32}"', html)
        assert "data-src" not in html
    assert "<script" not in "".join(html for _, html in items)


def test_page_survives_a_step_image_read_that_fails(app, client, model, monkeypatch):
    recipe = _recipe(slug="sturdy-cookies")
    engine.build_step_images(recipe)

    class Broken:
        def filter(self, *_args):
            raise RuntimeError("relation recipe_step_image does not exist")

    monkeypatch.setattr(public_engine.RecipeStepImage, "query", Broken(), raising=False)

    response = client.get("/r/sturdy-cookies")

    assert response.status_code == 200
    assert "public-step-sketch" not in response.get_data(as_text=True)


def test_markdown_view_leaves_the_step_image_control_out(app, client, model):
    recipe = _recipe(slug="markdown-cookies")
    engine.build_step_images(recipe)

    body = client.get("/r/markdown-cookies", headers=MARKDOWN).get_data(as_text=True)

    assert f"1. {STEPS[0]}" in body
    assert "Show sketch" not in body and "Hide sketch" not in body
    assert "step=" not in body


def test_json_ld_step_image_is_added_only_where_there_is_a_sketch(app):
    recipe = _recipe()
    with app.test_request_context("/"):
        with_sketches = _recipe_json_ld(
            recipe,
            "https://example.org/r/x",
            None,
            step_sketches=[None, {"url": "https://example.org/sketch-2.jpg"}, None],
        )
        without = _recipe_json_ld(recipe, "https://example.org/r/x", None)

    steps = with_sketches["recipeInstructions"]
    assert steps[1]["image"] == "https://example.org/sketch-2.jpg"
    assert "image" not in steps[0] and "image" not in steps[2]
    assert all("image" not in step for step in without["recipeInstructions"])


def test_step_image_css_keeps_the_control_a_touch_target_and_hides_the_other_label():
    css = (MIGRATIONS.parent / "static" / "css" / "recipe-site.css").read_text()
    summary = re.search(r"\.public-step-sketch summary \{(.*?)\}", css, re.S).group(1)

    assert "min-height: 44px" in summary
    assert ".public-step-sketch[open] .public-step-sketch-show" in css
    assert ".public-step-sketch:not([open]) .public-step-sketch-hide" in css


# ── The image route ──────────────────────────────────────────────────────────


def test_step_image_route_serves_a_public_recipes_sketch_cacheably(app, client, model):
    recipe = _recipe()
    engine.build_step_images(recipe)
    version = _row(recipe, STEPS[0]).version

    response = client.get(f"/api/recipes/{recipe.id}/image?step={version}")

    assert response.status_code == 200
    # JPEG: Google's Recipe guidelines accept .jpg, .png or .gif for a step image.
    assert response.mimetype == "image/jpeg"
    assert response.headers["Cache-Control"] == "public, max-age=86400"
    # Like the hero: no cookie and no Vary, so a shared cache can keep it.
    assert "Set-Cookie" not in response.headers and "Vary" not in response.headers
    with Image.open(io.BytesIO(response.data)) as image:
        assert image.size == (800, 597)


@pytest.mark.parametrize(
    "query",
    ["step=3", "step=../../etc/passwd", "step=", "step=" + "A" * 32, "step=" + "a" * 33],
)
def test_step_image_route_rejects_a_malformed_step(app, client, model, query):
    recipe = _recipe()

    assert client.get(f"/api/recipes/{recipe.id}/image?{query}").status_code == 400


def test_step_image_route_cannot_be_combined_with_a_width_or_the_pin(app, client, model):
    recipe = _recipe()
    engine.build_step_images(recipe)
    version = _row(recipe, STEPS[0]).version

    for extra in ("w=400", "pin=1"):
        response = client.get(f"/api/recipes/{recipe.id}/image?step={version}&{extra}")
        assert response.status_code == 400


def test_step_image_route_404s_for_an_unknown_version_or_another_recipes(app, client, model):
    recipe, other = _recipe(), _recipe()
    engine.build_step_images(recipe)
    version = _row(recipe, STEPS[0]).version

    assert client.get(f"/api/recipes/{recipe.id}/image?step={'0' * 32}").status_code == 404
    assert client.get(f"/api/recipes/{other.id}/image?step={version}").status_code == 404


def test_step_image_route_keeps_a_private_recipes_sketch_private(app, client, model):
    recipe = _recipe()
    engine.build_step_images(recipe)
    version = _row(recipe, STEPS[0]).version
    recipe.is_public = False
    db.session.commit()

    assert client.get(f"/api/recipes/{recipe.id}/image?step={version}").status_code == 404


# ── The backfill script ──────────────────────────────────────────────────────


@pytest.fixture
def no_pause(monkeypatch):
    pauses = []
    monkeypatch.setattr(backfill.time, "sleep", pauses.append)
    return pauses


def _report_lines(caplog):
    return [record.getMessage() for record in caplog.records if record.name == backfill.logger.name]


def test_backfill_step_images_draws_published_recipes_and_reports_none_missing(
    app, model, no_pause, caplog
):
    public, private = _recipe(slug="cookies"), _recipe(is_public=False, slug="secret")
    caplog.set_level("INFO")

    assert backfill.main([], app=app) == 0

    assert engine.missing_steps(public) == []
    assert _rows(private) == {}
    lines = _report_lines(caplog)
    assert "Report: 1 recipe(s), 3 step(s), 3 with a sketch, 0 without." in lines
    assert not [line for line in lines if line.startswith("MISSING")]


def test_backfill_step_images_retries_three_times_and_reports_the_step_with_its_reason(
    app, model, no_pause, caplog
):
    _recipe(slug="cookies")
    model.fails = {"Whisk the flour": ServerError(503, {"error": {"message": "overloaded"}})}
    caplog.set_level("INFO")

    assert backfill.main([], app=app) == 0

    assert len([call for call in model.calls if "Whisk the flour" in call.prompt]) == 3
    # The other steps were drawn once, not once per round.
    assert len(model.calls) == 5
    assert no_pause == [backfill.RETRY_PAUSE_SECONDS] * 3
    lines = _report_lines(caplog)
    assert "Report: 1 recipe(s), 3 step(s), 2 with a sketch, 1 without." in lines
    assert (
        "MISSING cookies step 2: 3 failed attempts, last: the model call failed (503): overloaded"
        in lines
    )

    # A second run finds the step out of tries and leaves it alone, still reported.
    model.calls.clear()
    caplog.clear()
    assert backfill.main([], app=app) == 0
    assert model.calls == []
    assert any(
        line.startswith("MISSING cookies step 2: 3 failed attempts")
        for line in _report_lines(caplog)
    )


def test_backfill_step_images_dry_run_reports_and_draws_nothing(app, model, caplog):
    _recipe(slug="cookies")
    caplog.set_level("INFO")

    assert backfill.main(["--dry-run"], app=app) == 0

    assert model.calls == [] and RecipeStepImage.query.count() == 0
    lines = _report_lines(caplog)
    assert "Report: 1 recipe(s), 3 step(s), 0 with a sketch, 3 without." in lines
    assert "MISSING cookies step 1: not attempted yet" in lines


def test_backfill_step_images_limit_and_slug_narrow_the_run(app, model, no_pause):
    first, second, third = _recipe(slug="a"), _recipe(slug="b"), _recipe(slug="c")

    assert backfill.main(["--limit", "1"], app=app) == 0
    drawn = [recipe for recipe in (first, second, third) if not engine.missing_steps(recipe)]
    assert len(drawn) == 1

    assert backfill.main(["--slug", "c"], app=app) == 0
    assert engine.missing_steps(db.session.get(Recipe, third.id)) == []


def test_backfill_step_images_stops_with_exit_1_when_nothing_can_be_drawn(
    app, model, no_pause, caplog
):
    _recipe(slug="a")
    _recipe(slug="b")
    model.fails = {"Cream the softened": ClientError(429, {"error": {"message": "quota"}})}
    caplog.set_level("INFO")

    assert backfill.main([], app=app) == 1

    # Stopped at the first recipe: no attempt burned on any step of either.
    assert len(model.calls) == 1
    assert RecipeStepImage.query.count() == 0
    lines = _report_lines(caplog)
    assert any(line.startswith("Stopped early: the model's quota is used up") for line in lines)
    assert len([line for line in lines if line.startswith("MISSING")]) == 6


def test_backfill_step_images_retry_failed_gives_a_step_fresh_tries(app, model, no_pause):
    recipe = _recipe(slug="cookies")
    model.fails = {"Whisk the flour": None}
    backfill.main([], app=app)
    assert engine.owed_steps(recipe) == []

    model.fails = {}
    assert backfill.main(["--retry-failed"], app=app) == 0

    assert engine.missing_steps(db.session.get(Recipe, recipe.id)) == []


def test_backfill_step_images_redraw_replaces_one_sketch(app, model, no_pause, caplog):
    recipe = _recipe(slug="cookies")
    backfill.main([], app=app)
    before = {text: _row(recipe, text).version for text in STEPS}
    model.calls.clear()

    assert backfill.main(["--redraw", "cookies:2"], app=app) == 0

    after = {text: _row(recipe, text).version for text in STEPS}
    assert after[STEPS[1]] != before[STEPS[1]]
    assert after[STEPS[0]] == before[STEPS[0]] and after[STEPS[2]] == before[STEPS[2]]
    assert len(model.calls) == 1
    # The old URL is gone, so the replaced sketch cannot be served again.
    old = app.test_client().get(f"/api/recipes/{recipe.id}/image?step={before[STEPS[1]]}")
    assert old.status_code == 404
    assert backfill.main(["--redraw", "cookies"], app=app) == 1


def test_backfill_step_images_skips_a_recipe_another_build_holds(
    app, model, no_pause, monkeypatch, caplog
):
    _recipe(slug="cookies")
    monkeypatch.setattr(engine, "safe_add", lambda _key, _value, timeout=None: False)
    caplog.set_level("INFO")

    assert backfill.main([], app=app) == 0

    assert model.calls == []
    assert any("another build holds it" in line for line in _report_lines(caplog))
