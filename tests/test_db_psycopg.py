import runpy
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import URL

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402


@pytest.mark.parametrize(
    "scheme",
    ["postgres", "postgresql", "postgresql+psycopg2", "postgresql+psycopg"],
)
def test_database_url_preserves_socket_and_escaped_credentials(monkeypatch, scheme):
    rest = "user:p%40ss%25@/db?host=%2Fcloudsql%2Fproject%3Aregion%3Adb&application_name=api"
    monkeypatch.setenv("DATABASE_URL", f"{scheme}://{rest}")
    settings = runpy.run_module("config")
    assert settings["SQLALCHEMY_DATABASE_URI"] == f"postgresql+psycopg://{rest}"


@pytest.mark.parametrize("url", ["sqlite:///:memory:", "postgresql+pg8000://localhost/db"])
def test_other_dialects_unchanged(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    assert runpy.run_module("config")["SQLALCHEMY_DATABASE_URI"] == url


@pytest.mark.parametrize(
    "url",
    ["postgresql://localhost/db", URL.create("postgresql+psycopg2", database="db")],
)
def test_flask_and_migrate_use_psycopg_for_overrides(url):
    pytest.importorskip("psycopg")
    app = create_app(TESTING=True, SQLALCHEMY_DATABASE_URI=url)
    with app.app_context():
        assert db.engine.dialect.driver == "psycopg"
        assert app.extensions["migrate"].db.engine is db.engine
