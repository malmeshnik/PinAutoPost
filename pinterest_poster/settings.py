import os
from pathlib import Path
from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.getenv('DJANGO_DEBUG', 'False').strip().lower() == 'true'
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY')
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set when DEBUG is disabled.")
    SECRET_KEY = 'development-only-insecure-key'

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]

INSTALLED_APPS = [
    'unfold',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework.authtoken',
    'django_celery_beat',
    'pinterest_app',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Serves static files when DEBUG is off (runserver does not).
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'pinterest_app.middleware.TimezoneMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'pinterest_poster.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'pinterest_poster.wsgi.application'

if os.getenv('DB_HOST'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('POSTGRES_DB', 'pinterest_db'),
            'USER': os.getenv('POSTGRES_USER', 'pinterest_user'),
            'PASSWORD': os.getenv('POSTGRES_PASSWORD', 'pinterest_pass'),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Will add PostgreSQL config in Docker step

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

LANGUAGE_CODE = 'ru'

LANGUAGES = [
    ('ru', _('Russian')),
    ('uk', _('Ukrainian')),
]

TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

LOCALE_PATHS = [
    BASE_DIR / 'locale',
]

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# Lets WhiteNoise serve app static files without a collectstatic step.
WHITENOISE_USE_FINDERS = True

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        # Integrations send "Authorization: Token <key>".
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
        'rest_framework.authentication.BasicAuthentication',
    ],
    'DEFAULT_THROTTLE_RATES': {
        # Only views that opt in with throttle_scope are limited.
        'auth_token': '10/min',
    },
}

# Persisted GraphQL queries of the Pinterest Analytics Overview page: the
# daily chart and the top pins list. When Pinterest rebuilds its frontend the
# hashes may change: copy the new ones from the browser (DevTools -> Network ->
# analytics.pinterest.com/_/graphql/, field "queryHash"). An empty value
# (e.g. passed through by docker-compose) keeps the default.
PINTEREST_ANALYTICS_TIMESERIES_QUERY_HASH = (
    os.getenv('PINTEREST_ANALYTICS_TIMESERIES_QUERY_HASH', '').strip()
    or '0aad76c8c04f5a2993fe89dbe439b62400e23844c3fe930bd98480326e566e09'
)
PINTEREST_ANALYTICS_TOP_PINS_QUERY_HASH = (
    os.getenv('PINTEREST_ANALYTICS_TOP_PINS_QUERY_HASH', '').strip()
    or '49fabac75c818d79000f8290b6bd29c2465bf0509afd8efe6ff0a9072204eb4b'
)

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_ADMIN_CHAT_ID = os.getenv('TELEGRAM_ADMIN_CHAT_ID')

# Dead proxies are replaced by a Proxyma residential proxy: one sticky session
# (a stable IP) per account. Proxyma credentials come from the reseller API
# when PROXYMA_API_KEY is set (API KEY in the Proxyma profile header), and
# from accounts that already use a Proxyma proxy otherwise.
PROXY_AUTO_REPLACE = os.getenv('PROXY_AUTO_REPLACE', 'True').strip().lower() not in ('0', 'false', 'no', 'off')
PROXYMA_API_KEY = os.getenv('PROXYMA_API_KEY', '').strip()
PROXYMA_API_URL = os.getenv('PROXYMA_API_URL', '').strip().rstrip('/') or 'https://api.proxyma1.io'
# Optional: use only this package (key from the Proxyma dashboard or API).
PROXYMA_PACKAGE_KEY = os.getenv('PROXYMA_PACKAGE_KEY', '').strip()
# A new proxy keeps the country of the old one when it is among the countries
# Proxyma offers (ISO codes, comma separated; empty: any country). Other
# European countries get GB, the rest PROXYMA_COUNTRY.
PROXYMA_COUNTRIES = [
    code.strip().upper()
    for code in (os.getenv('PROXYMA_COUNTRIES', '').strip() or 'US,GB').split(',')
    if code.strip()
]
PROXYMA_COUNTRY = os.getenv('PROXYMA_COUNTRY', '').strip().upper() or 'US'
# How long a port of a list created by the service keeps its IP, in seconds
# (Proxyma: 0 changes the IP on every request).
PROXYMA_ROTATION_PERIOD = int(os.getenv('PROXYMA_ROTATION_PERIOD', '').strip() or 86400)
# Every account gets an exit IP of its own. True lets a new proxy use an IP
# another account already has when there is no free one.
PROXY_ALLOW_SHARED_IP = os.getenv('PROXY_ALLOW_SHARED_IP', 'False').strip().lower() in ('1', 'true', 'yes', 'on')

# Celery Configuration
CELERY_BROKER_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = os.getenv('CELERY_TASK_ALWAYS_EAGER', 'False').strip().lower() == 'true'

from celery.schedules import crontab

CELERY_BEAT_SCHEDULE = {
    'refresh-boards-daily': {
        'task': 'pinterest_app.tasks.refresh_all_accounts_boards_task',
        'schedule': crontab(hour=0, minute=0),
    },
    'refresh-account-stats-daily': {
        'task': 'pinterest_app.tasks.refresh_all_accounts_stats_task',
        'schedule': crontab(hour=1, minute=0),
    },
    'check-account-proxies': {
        'task': 'pinterest_app.tasks.check_all_account_proxies_task',
        'schedule': crontab(minute='*/30'),
    },
    # The health monitor itself runs as `manage.py monitor_system_health`.
    'celery-beat-heartbeat': {
        'task': 'pinterest_app.tasks.record_beat_heartbeat_task',
        'schedule': crontab(minute='*/1'),
    },
}

# Unfold Configuration
from django.templatetags.static import static

UNFOLD = {
    "SITE_TITLE": _("PinAutoPost Admin"),
    "SITE_HEADER": _("PinAutoPost"),
    "SCRIPTS": [
        lambda request: static("pinterest_app/js/timezone.js"),
    ],
    "DASHBOARD_CALLBACK": "pinterest_app.dashboard.dashboard_callback",
}
