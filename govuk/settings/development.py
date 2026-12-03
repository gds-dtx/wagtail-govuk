import os

from .base import *

# Development settings - these are used, as a default, for local development
# and any deployed dev environments.

DEBUG = True
WHITENOISE_USE_FINDERS = True
INCOMING_REQUEST_INFO_LOGGING = True
CONTENT_DISCOVERY_REQUEST_INFO_LOGGING = True

SECURE_HSTS_SECONDS = 0
SESSION_COOKIE_SECURE = False
# Local development is over plaintext HTTP, so a secure-only CSRF cookie would
# never be sent back and every admin form would fail its CSRF check.
CSRF_COOKIE_SECURE = False

# This is a secret key used for cryptographic signing and is not suitable
# for production use. This govuk.settings.development is for local development only.
SECRET_KEY = "abc123"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

WAGTAILADMIN_BASE_URL = "http://localhost:8000"
# run_service listens apart from runserver, so MCP clients are sent there: its
# discovery documents and OAuth endpoints, not the site's, must answer them.
MCP_BASE_URL = os.getenv("MCP_BASE_URL", "http://localhost:8001").strip().rstrip("/")

FEATURE_FLAGS = {
    "SKILLS": True,
    "FEEDBACK": True,
    "CATALOGUE": True,
    "AI": True,
    "GOOGLE_ANALYTICS": True,
}
# base.py chose the CSP from its own flags.
SECURE_CSP = with_google_analytics_csp(SECURE_CSP)

# Serve AI search's service paths from Django so it works without run_service.
AI_SEARCH_IN_DJANGO = True
