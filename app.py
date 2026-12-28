"""
Tastes Like Good - Vegan Recipe Generator

A Flask application for viewing and generating vegan recipes using Google's Gemini AI models.
Features OAuth authentication, AI-powered recipe generation with schema validation,
and a recipe browsing interface.

Refactored into a modular architecture with:
- config.py: Configuration and environment loading
- validators/: Recipe validation logic
- services/: Business logic (Gemini, images, stock images, models)
- repositories/: Data persistence with file locking
- blueprints/: Route handlers (recipes, generation, API)
"""

import os

from flask import Flask, current_app, render_template, request
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

# Import blueprints
from auth import auth_bp
from blueprints.agent_api_bp import agent_api_bp
from blueprints.api_bp import api_bp
from blueprints.auth_api_bp import auth_api_bp
from blueprints.collections_api_bp import collections_api_bp
from blueprints.feedback_bp import feedback_bp
from blueprints.generation_api_bp import generation_api_bp
from blueprints.generation_bp import generation_bp
from blueprints.mcp_bp import mcp_bp
from blueprints.openapi_bp import openapi_bp
from blueprints.public_bp import public_bp
from blueprints.recipes_api_bp import recipes_api_bp
from blueprints.recipes_bp import recipes_bp
from blueprints.worker_api_bp import worker_api_bp
from utils.logging_config import setup_logging
from utils.static_assets import register_static_versioning

# Import session utilities
from utils.session_utils import get_or_create_session_id

# Initialize logger
logger = setup_logging()


def _register_image_cache_hygiene(app):
    """Strip CORS headers from the public recipe-image endpoint.

    Recipe images are consumed same-origin through the Express proxy and
    must be cacheable by shared caches (CDN/browser). Flask-CORS decorates
    every response app-wide, which stamped Access-Control-Allow-Origin
    (reflecting whatever dev origin was allowed) + Vary onto image bytes and
    defeated caching (cookbook #3164). Must be called BEFORE CORS(app):
    Flask runs app-level after_request functions in reverse registration
    order, so this runs after Flask-CORS has added its headers.
    """

    @app.after_request
    def strip_cors_from_recipe_images(response):
        if request.endpoint == "generation_api.serve_recipe_image":
            for header in (
                "Access-Control-Allow-Origin",
                "Access-Control-Allow-Credentials",
                "Access-Control-Expose-Headers",
                "Vary",
            ):
                response.headers.pop(header, None)
        return response


def request_too_large(error):
    """A body over MAX_CONTENT_LENGTH (KAN-408): a JSON refusal, not an HTML page."""
    return {"error": "The request body is too large"}, 413


def refuse_declared_oversize_body():
    """Refuse a declared oversize body before any route runs (KAN-408).

    Werkzeug checks MAX_CONTENT_LENGTH only when a route reads the body, so a
    route that never reads it (logout, say) would otherwise run as normal.
    """
    limit = current_app.config.get("MAX_CONTENT_LENGTH")
    if limit is not None and (request.content_length or 0) > limit:
        return request_too_large(None)
    return None


def create_app(**config_overrides):
    """
    Application factory for creating the Flask app.

    Args:
        **config_overrides: Flask config values to apply after the default
            environment-driven config has loaded but before extensions are
            initialized. Tests use this to bind the SQLAlchemy engine to
            ``sqlite:///:memory:`` from the start, avoiding a brief window
            where the engine would otherwise pick up the file-based dev DB
            from ``config.py`` (issue #118).

    Returns:
        Flask: Configured Flask application
    """
    app = Flask(__name__)

    # Trust proxy headers (X-Forwarded-Host, X-Forwarded-Proto, etc.)
    # so url_for(_external=True) generates correct public URLs
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

    # Configure secret key for sessions.
    # In production this MUST be set via Secret Manager — ephemeral keys break
    # all sessions on every Cloud Run instance restart.
    _secret_key = os.environ.get("FLASK_SECRET_KEY")
    if not _secret_key:
        if os.environ.get("FLASK_ENV") == "production":
            raise RuntimeError(
                "FLASK_SECRET_KEY must be set in production. "
                "Add it to Secret Manager and wire it via --set-secrets."
            )
        _secret_key = os.urandom(24)
    app.secret_key = _secret_key

    # Session cookie scope. In production, allow one cookie to cover both
    # the apex and www subdomains so OAuth state survives when Google
    # redirects the user to a different variant of the host than the one
    # they started on. SESSION_COOKIE_DOMAIN is read from env so local
    # dev (no domain) still works.
    session_cookie_domain = os.environ.get("SESSION_COOKIE_DOMAIN")
    if session_cookie_domain:
        app.config["SESSION_COOKIE_DOMAIN"] = session_cookie_domain
    if os.environ.get("FLASK_ENV") == "production":
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
        app.config["SESSION_COOKIE_HTTPONLY"] = True

    # Configure Database
    from config import (
        SQLALCHEMY_DATABASE_URI,
        SQLALCHEMY_TRACK_MODIFICATIONS,
        normalize_database_uri,
    )

    app.config["SQLALCHEMY_DATABASE_URI"] = SQLALCHEMY_DATABASE_URI
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = SQLALCHEMY_TRACK_MODIFICATIONS

    # Agent tool switches (KAN-401). Held in app.config, not read from the
    # module at request time, so a test can set them per app.
    from config import AGENT_TOOLS_GENERATE_IMAGE, AGENT_TOOLS_GENERATE_TEXT, AGENT_TOOLS_READ

    app.config["AGENT_TOOLS_READ"] = AGENT_TOOLS_READ
    app.config["AGENT_TOOLS_GENERATE_TEXT"] = AGENT_TOOLS_GENERATE_TEXT
    app.config["AGENT_TOOLS_GENERATE_IMAGE"] = AGENT_TOOLS_GENERATE_IMAGE

    # Apply caller-supplied overrides (e.g. test fixtures binding to
    # sqlite:///:memory:) before extensions latch on to the URI.
    from config import MARKDOWN_FOR_AGENTS, RECIPE_NUTRITION_ENABLED

    app.config["MARKDOWN_FOR_AGENTS"] = MARKDOWN_FOR_AGENTS
    app.config["RECIPE_NUTRITION_ENABLED"] = RECIPE_NUTRITION_ENABLED

    from config import MAX_CONTENT_LENGTH

    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
    # First before_request hook, so an oversize request does no other work.
    app.before_request(refuse_declared_oversize_body)

    if config_overrides:
        app.config.update(config_overrides)
        app.config["SQLALCHEMY_DATABASE_URI"] = normalize_database_uri(
            app.config["SQLALCHEMY_DATABASE_URI"]
        )

    if app.config["MARKDOWN_FOR_AGENTS"] is True:
        from utils.markdown_for_agents import (
            PublicPagesMarkdown,
            escape_attributes_for_markdown,
        )

        # Outside ProxyFix, so it adds one frame to the public pages only.
        app.wsgi_app = PublicPagesMarkdown(app.wsgi_app)
        app.after_request(escape_attributes_for_markdown)

    # Initialize extensions
    from extensions import cache, db, migrate

    db.init_app(app)
    migrate.init_app(app, db)

    # Response cache. Priority: VALKEY_HOST (prod, IAM or password auth) >
    # REDIS_URL (local docker) > in-process SimpleCache. An unreachable
    # Valkey degrades to SimpleCache instead of failing startup; per-call
    # failures are absorbed by utils/cache_utils safe_get/safe_set.
    # Tests may pre-set CACHE_TYPE via config_overrides to skip this block.
    # All Valkey env reads live in utils/valkey_config (KAN-160); config.py
    # re-exports the import-time snapshot that tests monkeypatch.
    if "CACHE_TYPE" not in app.config:
        from config import REDIS_URL, VALKEY_AUTH_MODE, VALKEY_HOST, VALKEY_PORT

        cache_client = None
        if VALKEY_HOST:
            if VALKEY_AUTH_MODE == "iam":
                from utils.valkey_auth import create_iam_redis_client

                cache_client = create_iam_redis_client(VALKEY_HOST, VALKEY_PORT)
            else:
                import redis

                from utils.valkey_config import resolve_valkey_config

                try:
                    cache_client = redis.StrictRedis(
                        host=VALKEY_HOST,
                        port=VALKEY_PORT,
                        # Resolved here, not at import time — same timing as
                        # the inline os.environ read this replaced.
                        password=resolve_valkey_config().password,
                        decode_responses=False,
                    )
                    cache_client.ping()
                except Exception:
                    logger.warning(
                        "Valkey at %s:%s unreachable — falling back to SimpleCache",
                        VALKEY_HOST,
                        VALKEY_PORT,
                        exc_info=True,
                    )
                    cache_client = None
        elif REDIS_URL:
            import redis

            try:
                cache_client = redis.from_url(REDIS_URL, decode_responses=False)
                cache_client.ping()
            except Exception:
                logger.warning(
                    "Redis at REDIS_URL unreachable — falling back to SimpleCache",
                    exc_info=True,
                )
                cache_client = None

        if cache_client is not None:
            app.config["CACHE_TYPE"] = "RedisCache"
            # cachelib accepts a pre-configured client via 'host'
            # (a CACHE_REDIS config key is not recognized by Flask-Caching).
            app.config["CACHE_REDIS_HOST"] = cache_client
            # Keys are already namespaced 'vgc:' by utils/cache_utils builders.
            app.config["CACHE_KEY_PREFIX"] = ""
            logger.info("Response cache: Valkey/Redis backend")
        else:
            app.config["CACHE_TYPE"] = "SimpleCache"
            if VALKEY_HOST or REDIS_URL:
                logger.warning(
                    "Response cache: in-memory SimpleCache fallback — "
                    "configured Valkey/Redis is unavailable"
                )
            else:
                logger.info("Response cache: in-memory SimpleCache (no Valkey/Redis configured)")
        app.config.setdefault("CACHE_DEFAULT_TIMEOUT", 300)

    cache.init_app(app)

    # Import models so they are registered with SQLAlchemy
    # This must be done after db is created / configured
    with app.app_context():
        import models  # noqa: F401

    # Production should continue using Flask-Migrate/Alembic as the primary path.

    # ####### DEVELOPMENT NOTE: creating tables quickly without migrations #######
    # # ***** (for example, for local development or testing), you can use db.create_all().  *****
    # # For local development or quick testing, db.create_all() creates tables
    # # without running migrations. Uncomment the following lines to use
    # # create_all() for quick local development without migrations.
    #
    # def create_tables_with_retry(app, db, attempts=5, delay_seconds=2):
    #     """
    #     Create database tables with retry logic.
    #
    #     Use only for temporary bootstrap scenarios (for example,
    #     local development, first-run smoke tests, or controlled deployment recovery).
    #     Prefer schema migrations for normal operation.
    #     """
    #     import time
    #     for attempt in range(attempts):
    #         try:
    #             db.create_all()
    #             app.logger.info("db.create_all() succeeded")
    #             return
    #         except Exception as e:
    #             app.logger.warning(f"db.create_all() attempt {attempt +1} failed: {e}")
    #             if attempt < attempts -1:
    #                 time.sleep(delay_seconds)
    #             else:
    #                 app.logger.error(f"db.create_all() gave up after {attempts} attempts")
    # # Uncomment the following line to use create_all() for quick local
    # # development without migrations.
    # create_tables_with_retry(app, db)
    # # Note: In production, rely on proper migrations instead of create_all()
    # # to manage schema changes.

    # Configure CORS to allow Angular frontend to call this API
    # Allow both dev (4200, 8080) and production origins
    cors_origins = [
        "http://localhost:3000",  # Angular dev server (ng serve)
        "http://localhost:4200",  # Angular dev server (legacy)
        "http://localhost:8080",  # Express server dev
        "http://127.0.0.1:3000",
        "http://127.0.0.1:4200",
        "http://127.0.0.1:8080",
    ]

    # Add production origins from environment if set
    if os.environ.get("PRODUCTION_ORIGIN"):
        cors_origins.append(os.environ.get("PRODUCTION_ORIGIN"))

    # Always allow the production domains
    cors_origins.extend(
        [
            "https://www.tasteslikegood.org",
            "https://tasteslikegood.org",
        ]
    )

    # Must stay before CORS(app) — see _register_image_cache_hygiene.
    _register_image_cache_hygiene(app)
    register_static_versioning(app)

    CORS(
        app,
        origins=cors_origins,
        supports_credentials=True,
        allow_headers=["Content-Type", "Authorization"],
        methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    )

    # Session middleware to ensure all users have session IDs
    @app.before_request
    def ensure_session_id():
        """
        Ensure all requests have a session ID for anonymous user tracking.

        This runs before every request and creates a session ID if one doesn't exist.
        For authenticated users, the session_id coexists with their user_id.
        """
        # Skip session creation for static files to avoid unnecessary overhead
        if request.endpoint and "static" in request.endpoint:
            return None

        # Skip the recipe-image endpoint: touching the session there attached
        # Set-Cookie + Vary: Cookie to every image response, making the
        # public, cacheable images uncacheable by any shared cache (cookbook
        # #3164). Private-image access control still reads the existing
        # session cookie inside the endpoint itself.
        if request.endpoint == "generation_api.serve_recipe_image":
            return None

        # Ensure session has an ID for tracking
        get_or_create_session_id()
        return None

    # Register blueprints
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(auth_api_bp)  # /api/auth/* endpoints
    app.register_blueprint(public_bp)  # No prefix - includes '/r/<slug>' and '/browse'
    app.register_blueprint(recipes_bp)  # No prefix - includes '/' and '/recipe/*'
    app.register_blueprint(generation_bp)  # No prefix - includes '/generate_recipe'
    app.register_blueprint(generation_api_bp)  # Prefix '/api' - Angular JSON endpoints
    app.register_blueprint(api_bp)  # Prefix '/api' set in blueprint
    app.register_blueprint(agent_api_bp)  # Prefix '/api/agent' set in blueprint
    app.register_blueprint(openapi_bp)  # /api/public/openapi.json
    app.register_blueprint(mcp_bp)  # /mcp
    app.register_blueprint(recipes_api_bp)  # Prefix '/api/recipes' set in blueprint
    app.register_blueprint(collections_api_bp)  # Prefix '/api/collections' set in blueprint
    app.register_blueprint(worker_api_bp)  # Prefix '/api/worker' set in blueprint
    app.register_blueprint(feedback_bp)  # Prefix '/api/feedback' (KAN-356)

    # Error handlers
    @app.errorhandler(404)
    def not_found(error):
        """Handle 404 errors with a friendly message."""
        return render_template("404.html"), 404

    app.register_error_handler(413, request_too_large)

    @app.errorhandler(410)
    def gone(error):
        """A deleted recipe's retired /r/<slug> (KAN-288): honestly gone, for good."""
        return render_template("410.html"), 410

    @app.errorhandler(Exception)
    def handle_unexpected_error(error):
        """Log and handle unexpected exceptions."""
        if isinstance(error, HTTPException):
            return error
        logger.exception(f"Unexpected error: {error}")
        return render_template("500.html"), 500

    return app


# Create the app instance
app = create_app()


if __name__ == "__main__":
    # Run the development server
    # In production, use a WSGI server like gunicorn or uwsgi
    port = int(os.environ.get("PORT", 5000))
    # Debug (werkzeug reloader + interactive debugger) stays on for local dev
    # but must never activate under FLASK_ENV=production — the debugger
    # evaluates arbitrary code on request
    app.run(
        debug=os.environ.get("FLASK_ENV") != "production",
        host="0.0.0.0",
        port=port,
    )
