"""
Configuration module for Tastes Like Good application.

Handles loading of:
- Application configuration from config.json
- Recipe validation schema
- Environment variables (API keys)
- Directory paths and caching settings
"""

import os
import json
from dotenv import load_dotenv
from typing import Dict, Any, Optional
from jsonschema import Draft7Validator
from sqlalchemy.engine import URL
import logging

from utils.valkey_config import resolve_valkey_config

logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()

# Configuration file path
CONFIG_PATH = "config.json"

# Directory and file paths
RECIPES_DIR = "recipes"
RECIPE_SCHEMA_PATH = "recipe_schema.json"

# Ensure the recipes directory exists
os.makedirs(RECIPES_DIR, exist_ok=True)

# API Keys
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
UNSPLASH_ACCESS_KEY = os.getenv("UNSPLASH_ACCESS_KEY")
GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "")
GCP_PROJECT_ID = os.getenv("GCP_PROJECT_ID", "")
GENAI_HTTP_TIMEOUT_MS = int(os.getenv("GENAI_HTTP_TIMEOUT_MS", "540000"))
WORKER_CLAIM_STALE_SECONDS = max(
    1,
    int(os.getenv("WORKER_CLAIM_STALE_SECONDS", "600")),
)

# Valkey/Redis response cache — every VALKEY_*/REDIS_URL env read lives in
# utils/valkey_config (KAN-160); see its docstring for what each var means.
# Resolved once at import time (same semantics as every other setting here);
# these module-level names are the ones tests monkeypatch.
_VALKEY = resolve_valkey_config()
VALKEY_HOST = _VALKEY.host
VALKEY_PORT = _VALKEY.port
VALKEY_AUTH_MODE = _VALKEY.auth_mode
REDIS_URL = _VALKEY.redis_url

# Default Model Configuration
DEFAULT_MODEL = os.getenv("GEMINI_DEFAULT_MODEL") or "gemini-3.8-flash"


def _resolve_image_model() -> str:
    if override := os.getenv("GEMINI_IMAGE_MODEL"):
        return override
    # KAN-581 preview. Local Flask runs normally leave FLASK_ENV unset.
    if os.getenv("FLASK_ENV", "development") in {"development", "dev", "staging"}:
        return "gemini-nano-banana-3"
    return "gemini-nano-banana-2.1"


IMAGE_MODEL = _resolve_image_model()


def _env_switch(name: str, default: bool) -> bool:
    """Read an on/off environment variable. Unset or empty means ``default``."""
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


# Agent tools (KAN-401): what AI agents may call through /api/agent/tools.
# One switch per offering, so text and image generation turn on and off
# independently. These never affect /api/generate, which the web app uses.
AGENT_TOOLS_READ = _env_switch("AGENT_TOOLS_READ", True)
# Before turning a generation switch on: the cookbook's Express proxy must be
# the version that applies the generation rate limit and the recipe write
# pause to /api/agent/tools/generate_* (cookbook server/agent-tools.ts). Flask
# has neither guard of its own.
AGENT_TOOLS_GENERATE_TEXT = _env_switch("AGENT_TOOLS_GENERATE_TEXT", False)
AGENT_TOOLS_GENERATE_IMAGE = _env_switch("AGENT_TOOLS_GENERATE_IMAGE", False)

# Markdown for agents (KAN-397): a GET for /r/<slug>, /browse or a hub that
# sends Accept: text/markdown gets the page as Markdown. Off serves HTML only.
MARKDOWN_FOR_AGENTS = _env_switch("MARKDOWN_FOR_AGENTS", True)

RECIPE_NUTRITION_ENABLED = _env_switch("RECIPE_NUTRITION_ENABLED", False)

# Request body ceiling (KAN-408). Express caps proxied bodies at 1 MB and
# answers 413 for both declared and chunked bodies; this is Flask's backstop.
# A Content-Length over it gets 413. A chunked body is never read past it
# (Werkzeug stops at the limit), so a route sees at most this many bytes.
MAX_CONTENT_LENGTH = 2 * 1024 * 1024

# Cache settings
_RECIPES_CACHE_TTL = int(os.getenv("RECIPES_CACHE_TTL", "60"))


def normalize_database_uri(uri: str | URL | None) -> str | URL | None:
    legacy = ("postgres", "postgresql", "postgresql+psycopg2")
    if uri is None:
        return None
    if isinstance(uri, URL):
        return uri.set(drivername="postgresql+psycopg") if uri.drivername in legacy else uri
    scheme, separator, rest = uri.partition("://")
    if separator and scheme in legacy:
        return f"postgresql+psycopg://{rest}"
    return uri


SQLALCHEMY_DATABASE_URI = normalize_database_uri(
    os.getenv("DATABASE_URL", "sqlite:///tasteslikegood.db")
)

SQLALCHEMY_TRACK_MODIFICATIONS = False

# Simple cache for recipe list to avoid reading all files on every request
_recipes_cache = {"data": None, "timestamp": 0}


def load_config() -> Dict[str, Any]:
    """
    Load application configuration from config.json.

    Returns:
        dict: Configuration dictionary, or empty dict if loading fails
    """
    try:
        with open(CONFIG_PATH, "r") as f:
            return json.load(f)  # type: ignore[no-any-return]
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.warning(f"Could not load config.json: {e}")
        return {}


def load_recipe_schema() -> Optional[Dict[str, Any]]:
    """
    Load the recipe validation schema from recipe_schema.json.

    Returns:
        dict: Recipe schema dictionary, or None if loading fails
    """
    try:
        with open(RECIPE_SCHEMA_PATH, "r") as schema_file:
            return json.load(schema_file)  # type: ignore[no-any-return]
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        logger.warning(f"Unable to load recipe schema. Error: {exc}")
        return None


def get_validator() -> Optional[Draft7Validator]:
    """
    Get a JSON Schema validator for recipe data.

    Returns:
        Draft7Validator: Validator instance, or None if schema loading failed
    """
    schema = load_recipe_schema()
    return Draft7Validator(schema) if schema else None


def get_api_key() -> Optional[str]:
    """
    Get the Google API key from environment variables.

    Returns:
        str: API key or None if not set
    """
    return GOOGLE_API_KEY


# Load configuration at module initialization
CONFIG = load_config()
RECIPE_SCHEMA = load_recipe_schema()
RECIPE_VALIDATOR = get_validator()
