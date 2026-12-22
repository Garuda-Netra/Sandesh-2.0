"""
SDH (SANDESH) - Django Settings
Production-ready configuration with Django Channels support.

Environment variables (via python-decouple):
  SECRET_KEY, DEBUG, ALLOWED_HOSTS, DATABASE_URL, REDIS_URL,
  CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET,
    TURN_SERVER_URL, TURN_SERVER_USERNAME, TURN_SERVER_CREDENTIAL,
    CHATBOT_PROVIDER, CHATBOT_OPENAI_API_KEY, CHATBOT_OPENAI_BASE_URL,
    CHATBOT_MODEL, CHATBOT_TEMPERATURE, CHATBOT_MAX_TOKENS, CHATBOT_SYSTEM_PROMPT
"""

import os
from pathlib import Path
from decouple import Config, RepositoryEnv, Csv
import dj_database_url

# ---------------------------------------------------------------------------
# Base Directories
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Configuration (python-decouple)
# ---------------------------------------------------------------------------
# Point to .env in the project root (one level above BASE_DIR)
env_path = BASE_DIR.parent / '.env'
if env_path.exists():
    config = Config(RepositoryEnv(str(env_path)))
else:
    from decouple import config # fallback to default behavior

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------
SECRET_KEY = config(
    'SECRET_KEY',
    default='django-insecure-sdh-sandesh-change-this-in-production-!!!'
)

DEBUG = config('DEBUG', default=True, cast=bool)

ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='localhost,127.0.0.1', cast=Csv())

# In local development / debugging, automatically allow all hosts (supports LAN/mobile IP access)
if DEBUG:
    if '*' not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append('*')

# Automatically trust Render external hostname if set
RENDER_EXTERNAL_HOSTNAME = os.environ.get('RENDER_EXTERNAL_HOSTNAME')
if RENDER_EXTERNAL_HOSTNAME:
    if RENDER_EXTERNAL_HOSTNAME not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
else:
    # Local fallback or general wildcard
    if '.onrender.com' not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append('.onrender.com')

# --- CSRF Trusted Origins for HTTPS deployments (Render / Railway / Local) ---
_csrf_origins = config('CSRF_TRUSTED_ORIGINS', default='http://localhost:8000,http://127.0.0.1:8000', cast=Csv())
CSRF_TRUSTED_ORIGINS = list(_csrf_origins)
if RENDER_EXTERNAL_HOSTNAME:
    _origin = f"https://{RENDER_EXTERNAL_HOSTNAME}"
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)
else:
    if "https://*.onrender.com" not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append("https://*.onrender.com")

# Trust Render SSL proxy header and forwarded host
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True


# ---------------------------------------------------------------------------
# Application Definition
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    'daphne',                          # Must be first for ASGI
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party
    'channels',
    'corsheaders',
    'cloudinary_storage',
    'cloudinary',

    # Local apps
    'users.apps.UsersConfig',
    'messaging.apps.MessagingConfig',
]

AUTHENTICATION_BACKENDS = [
    'users.backends.EmailPhoneUsernameBackend',
    'django.contrib.auth.backends.ModelBackend',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',         # Static files in prod
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'users.middleware.SessionSecurityMiddleware',
    'users.middleware.UserSessionTrackingMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'sdh.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR.parent / 'frontend' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'users.context_processors.clerk_config',
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# ASGI / Django Channels
# ---------------------------------------------------------------------------
ASGI_APPLICATION = 'sdh.asgi.application'

WSGI_APPLICATION = 'sdh.wsgi.application'

# Channel layers -- use Redis in production, in-memory for development
_REDIS_URL = config('REDIS_URL', default='')

if _REDIS_URL:
    if _REDIS_URL.startswith('rediss://'):
        # Secure connections (like Upstash TLS) require disabling cert checks in some environments
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels_redis.pubsub.RedisPubSubChannelLayer',
                'CONFIG': {
                    'hosts': [{
                        'address': _REDIS_URL,
                        'ssl_cert_reqs': 'none',
                        'health_check_interval': 30,
                    }],
                    'symmetric_encryption_keys': [SECRET_KEY],
                    'capacity': 1500,
                    'expiry': 10,
                },
            },
        }
        CACHES = {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': _REDIS_URL,
                'OPTIONS': {
                    'ssl_cert_reqs': 'none',
                    'health_check_interval': 30,
                }
            }
        }
    else:
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels_redis.core.RedisChannelLayer',
                'CONFIG': {
                    'hosts': [_REDIS_URL],
                },
            },
        }
        CACHES = {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': _REDIS_URL,
            }
        }
else:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels.layers.InMemoryChannelLayer',
        },
    }
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'sdh-presence-cache',
        }
    }

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
# Reads DATABASE_URL env var. Falls back to SQLite for local development.
DATABASES = {
    'default': dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600,
        conn_health_checks=True,
    )
}

# ---------------------------------------------------------------------------
# Password Validation
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ---------------------------------------------------------------------------
# Internationalization
# ---------------------------------------------------------------------------
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Static & Media Files
# ---------------------------------------------------------------------------
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATIC_ROOT.mkdir(parents=True, exist_ok=True)
STATICFILES_DIRS = [BASE_DIR.parent / 'frontend' / 'static']

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
(MEDIA_ROOT / 'avatars').mkdir(parents=True, exist_ok=True)
(MEDIA_ROOT / 'moments').mkdir(parents=True, exist_ok=True)
(MEDIA_ROOT / 'moments' / 'songs').mkdir(parents=True, exist_ok=True)
(MEDIA_ROOT / 'files').mkdir(parents=True, exist_ok=True)
(MEDIA_ROOT / 'group_files').mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Cloudinary Configuration (Media/File Storage)
# ---------------------------------------------------------------------------
_CLOUDINARY_CLOUD_NAME = config('CLOUDINARY_CLOUD_NAME', default='')
_CLOUDINARY_API_KEY = config('CLOUDINARY_API_KEY', default='')
_CLOUDINARY_API_SECRET = config('CLOUDINARY_API_SECRET', default='')

_CLOUDINARY_URL = config('CLOUDINARY_URL', default='')
if _CLOUDINARY_URL and not (_CLOUDINARY_CLOUD_NAME and _CLOUDINARY_API_KEY and _CLOUDINARY_API_SECRET):
    import urllib.parse
    try:
        parsed_c = urllib.parse.urlparse(_CLOUDINARY_URL)
        if parsed_c.hostname:
            _CLOUDINARY_CLOUD_NAME = parsed_c.hostname
        if parsed_c.username:
            _CLOUDINARY_API_KEY = parsed_c.username
        if parsed_c.password:
            _CLOUDINARY_API_SECRET = parsed_c.password
    except Exception:
        pass

if _CLOUDINARY_CLOUD_NAME and _CLOUDINARY_API_KEY and _CLOUDINARY_API_SECRET:
    # Production: use Cloudinary for user-uploaded files
    CLOUDINARY_STORAGE = {
        'CLOUD_NAME': _CLOUDINARY_CLOUD_NAME,
        'API_KEY': _CLOUDINARY_API_KEY,
        'API_SECRET': _CLOUDINARY_API_SECRET,
        'SECURE': True,
        'SECURE_URLS': True,
    }

    try:
        import cloudinary
        cloudinary.config(
            cloud_name=_CLOUDINARY_CLOUD_NAME,
            api_key=_CLOUDINARY_API_KEY,
            api_secret=_CLOUDINARY_API_SECRET,
            secure=True,
        )
    except Exception:
        pass

    STORAGES = {
        'default': {
            'BACKEND': 'sdh.storage.SmartMediaCloudinaryStorage',
        },
        'staticfiles': {
            'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage',
        },
    }
else:
    # Local development or fallback when Cloudinary is not configured: use filesystem storage
    STORAGES = {
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
        },
        'staticfiles': {
            'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage',
        },
    }

# ---------------------------------------------------------------------------
# TURN Server Configuration (WebRTC Voice/Video Calls)
# ---------------------------------------------------------------------------
# These are passed to the frontend via a template context processor
# so webrtc.js can include TURN credentials in its ICE server list.
TURN_SERVER_URL = config('TURN_SERVER_URL', default='')
TURN_SERVER_USERNAME = config('TURN_SERVER_USERNAME', default='')
TURN_SERVER_CREDENTIAL = config('TURN_SERVER_CREDENTIAL', default='')

# ---------------------------------------------------------------------------
# Chatbot Configuration
# ---------------------------------------------------------------------------
CHATBOT_PROVIDER = config('CHATBOT_PROVIDER', default='local')
GEMINI_API_KEY = config('GEMINI_API_KEY', default='')

# Workaround: If the system environment has the placeholder, force read from .env
if GEMINI_API_KEY == 'your_api_key_here' or GEMINI_API_KEY == '':
    _env_file = BASE_DIR.parent / '.env'
    if _env_file.exists():
        with open(_env_file, 'r', encoding='utf-8') as f:
            for line in f:
                if line.strip().startswith('GEMINI_API_KEY='):
                    val = line.split('=', 1)[1].strip().strip('\"\'')
                    if val and val != 'your_api_key_here':
                        GEMINI_API_KEY = val
                    break

CHATBOT_MODEL = config('CHATBOT_MODEL', default='gemini-2.5-flash')
CHATBOT_TEMPERATURE = config('CHATBOT_TEMPERATURE', default=0.7, cast=float)
CHATBOT_MAX_TOKENS = config('CHATBOT_MAX_TOKENS', default=500, cast=int)
CHATBOT_SYSTEM_PROMPT = config('CHATBOT_SYSTEM_PROMPT', default='')
GEMINI_API_KEY_2 = config('GEMINI_API_KEY_2', default='')

# ---------------------------------------------------------------------------
# Spotify Configuration
# ---------------------------------------------------------------------------
SPOTIFY_CLIENT_ID = config('SPOTIFY_CLIENT_ID', default='')
SPOTIFY_CLIENT_SECRET = config('SPOTIFY_CLIENT_SECRET', default='')

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/messaging/chat/'
LOGOUT_REDIRECT_URL = '/'

# Clerk Authentication Configuration
# ---------------------------------------------------------------------------
CLERK_PUBLISHABLE_KEY = config('CLERK_PUBLISHABLE_KEY', default='')
CLERK_SECRET_KEY = config('CLERK_SECRET_KEY', default='')
CLERK_WEBHOOK_SIGNING_SECRET = config('CLERK_WEBHOOK_SIGNING_SECRET', default='')
CLERK_ISSUER = config('CLERK_ISSUER', default='')
CLERK_SESSION_REVALIDATION_SECONDS = config('CLERK_SESSION_REVALIDATION_SECONDS', default=60, cast=int)
CLERK_API_FAILURE_GRACE_SECONDS = config('CLERK_API_FAILURE_GRACE_SECONDS', default=300, cast=int)

AUTH_USER_MODEL = 'auth.User'

# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
CSRF_COOKIE_HTTPONLY = False       # JS needs CSRF token
CSRF_COOKIE_SAMESITE = 'Lax'


# ---------------------------------------------------------------------------
# Security Headers (tighten for production)
# ---------------------------------------------------------------------------
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'

if not DEBUG:
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# ---------------------------------------------------------------------------
# CORS (optional -- for API use)
# ---------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:8000,http://127.0.0.1:8000',
    cast=Csv()
)

# ---------------------------------------------------------------------------
# File Upload Limits
# ---------------------------------------------------------------------------
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024   # 10 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024   # 10 MB

# ---------------------------------------------------------------------------
# Default Primary Key
# ---------------------------------------------------------------------------
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': config('DJANGO_LOG_LEVEL', default='INFO'),
            'propagate': False,
        },
    },
}

# Email Configuration
EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='Sandesh Messenger <noreply@sandesh.com>')

if EMAIL_HOST_USER and EMAIL_HOST_PASSWORD:
    EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
else:
    EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend')
