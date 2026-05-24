"""
Django settings for Breathe ESG Carbon Accounting Platform.

Design Philosophy:
- Multi-tenancy at the application layer (Organization-scoped queries)
- PostgreSQL with JSONB for semi-structured raw data storage
- Immutable raw uploads with SHA-256 checksums for audit integrity
- All models use UUID primary keys to prevent ID enumeration and support distributed systems
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables from .env file (for local development)
load_dotenv()

# Build paths inside the project
BASE_DIR = Path(__file__).resolve().parent.parent

# =============================================================================
# SECURITY SETTINGS
# =============================================================================
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-key-change-in-production-!@#")
DEBUG = os.getenv("DEBUG", "True").lower() == "true"

# In production, explicitly list allowed hosts
ALLOWED_HOSTS = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# =============================================================================
# APPLICATION DEFINITION
# =============================================================================
DJANGO_APPS = [
    "django.contrib.admin",           # Built-in admin for quick data inspection
    "django.contrib.auth",            # User authentication
    "django.contrib.contenttypes",    # Generic foreign key support
    "django.contrib.sessions",        # Session management
    "django.contrib.messages",        # Flash messages
    "django.contrib.staticfiles",     # Static file serving
]

THIRD_PARTY_APPS = [
    "rest_framework",                 # Django REST Framework for API endpoints
    "rest_framework.authtoken",       # Token authentication for API clients
    "corsheaders",                    # Cross-Origin Resource Sharing
    "django_filters",                 # Filtering support for API queries
]

# Our custom apps - ordered by dependency (least dependent first)
LOCAL_APPS = [
    "apps.core",                      # Base models, mixins, utilities (no dependencies)
    "apps.organizations",             # Multi-tenancy root (depends on core)
    "apps.facilities",                # Plants/offices (depends on organizations)
    "apps.factors",                   # Emission factors (depends on core)
    "apps.ingestion",                 # Raw data ingestion (depends on organizations, facilities)
    "apps.activities",                # Normalized activity records (depends on ingestion, factors)
    "apps.audit",                     # Immutable audit logging (depends on activities)
    "apps.dashboard",                 # Summary APIs (depends on activities)
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# =============================================================================
# MIDDLEWARE
# =============================================================================
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # Serve static files in production
    "corsheaders.middleware.CorsMiddleware",       # CORS - must be before CommonMiddleware
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Custom middleware to capture request IP for audit logs
    "apps.audit.middleware.AuditMiddleware",
]

# =============================================================================
# URL CONFIGURATION
# =============================================================================
ROOT_URLCONF = "config.urls"

# =============================================================================
# TEMPLATE CONFIGURATION
# =============================================================================
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# =============================================================================
# WSGI APPLICATION
# =============================================================================
WSGI_APPLICATION = "config.wsgi.application"

# =============================================================================
# DATABASE CONFIGURATION
# =============================================================================
# PostgreSQL is mandatory for this project because:
# 1. JSONB fields for storing raw source data flexibly
# 2. ArrayField for utility account numbers
# 3. Robust transaction support for audit trails
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "breathe_esg"),
        "USER": os.getenv("DB_USER", "postgres"),
        "PASSWORD": os.getenv("DB_PASSWORD", "postgres"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        "OPTIONS": {
            "connect_timeout": 10,
        },
        "TEST": {
            "NAME": "test_breathe_esg",
        },
    }
}

# =============================================================================
# PASSWORD VALIDATION
# =============================================================================
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# =============================================================================
# INTERNATIONALIZATION
# =============================================================================
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True  # Always use timezone-aware datetimes for audit accuracy

# =============================================================================
# STATIC & MEDIA FILES
# =============================================================================
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# WhiteNoise compression for production
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

# Media files - where uploaded raw CSV/JSON files are stored
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# =============================================================================
# DEFAULT PRIMARY KEY FIELD TYPE
# =============================================================================
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# =============================================================================
# DJANGO REST FRAMEWORK CONFIGURATION
# =============================================================================
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,  # Analysts review data in manageable chunks
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.OrderingFilter",
        "rest_framework.filters.SearchFilter",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "EXCEPTION_HANDLER": "apps.core.exceptions.custom_exception_handler",
}

# =============================================================================
# CORS CONFIGURATION
# =============================================================================
# Allow React frontend running on localhost:3000 or Vite default port 5173
CORS_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]

# In production, read from environment
if os.getenv("FRONTEND_URL"):
    CORS_ALLOWED_ORIGINS.append(os.getenv("FRONTEND_URL"))

CORS_ALLOW_CREDENTIALS = True

# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django.log",
            "maxBytes": 10485760,  # 10MB
            "backupCount": 5,
            "formatter": "verbose",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file"],
            "level": "INFO",
        },
        "apps.ingestion": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
        },
        "apps.activities": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
        },
    },
}

# Create logs directory if it doesn't exist
os.makedirs(BASE_DIR / "logs", exist_ok=True)
