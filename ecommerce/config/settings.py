"""
Configuración del proyecto Django - Fotografía Vitale.

Los valores sensibles (SECRET_KEY, credenciales de Mercado Pago) se leen
desde el archivo .env (ver .env.example).
"""
import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env", override=True)


def _env_list(nombre, default=""):
    """Lee una variable de entorno separada por comas y la devuelve como lista."""
    items = [v.strip() for v in os.getenv(nombre, default).split(",") if v.strip()]
    if nombre == "DJANGO_ALLOWED_HOSTS" and "testserver" not in items:
        items.append("testserver")
    return items


# ---------------------------------------------------------------------------
# Seguridad (Lectura estricta desde .env, DEBUG=False por defecto en producción)
# ---------------------------------------------------------------------------
DEBUG = os.getenv("DJANGO_DEBUG", os.getenv("DEBUG", "False")).strip().lower() in (
    "1",
    "true",
    "yes",
    "si",
)

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", os.getenv("SECRET_KEY", "")).strip()
if not SECRET_KEY:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY (o SECRET_KEY) no está definida en el archivo .env."
    )

# Cabeceras y Cookies de Seguridad
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG

# Hosts permitidos (dominio de producción en PythonAnywhere y desarrollo)
ALLOWED_HOSTS = [
    'fotografiavitale.com.ar',
    'www.fotografiavitale.com.ar',
    'fotografiavitale.pythonanywhere.com',
    '.pythonanywhere.com',
    'localhost',
    '127.0.0.1',
    'testserver',
]
for _host in _env_list("DJANGO_ALLOWED_HOSTS"):
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

# Orígenes confiables para CSRF en producción (login, registro, carrito y pasarelas de pago)
CSRF_TRUSTED_ORIGINS = [
    'https://fotografiavitale.com.ar',
    'https://www.fotografiavitale.com.ar',
    'https://fotografiavitale.pythonanywhere.com',
    'https://*.pythonanywhere.com',
    'http://localhost:8000',
    'http://127.0.0.1:8000',
]
for _origin in _env_list("DJANGO_CSRF_TRUSTED_ORIGINS"):
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)

# Encabezado SSL para proxy reverso de PythonAnywhere (Nginx HTTPS -> WSGI)
# Garantiza que request.is_secure() y request.build_absolute_uri() usen HTTPS en callbacks de Mercado Pago
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


# ---------------------------------------------------------------------------
# Aplicaciones
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Apps propias
    "catalogo.apps.CatalogoConfig",
    "pedidos.apps.PedidosConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "catalogo.middleware.ContadorVisitasMiddleware",
]


ROOT_URLCONF = "config.urls"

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

WSGI_APPLICATION = "config.wsgi.application"


# ---------------------------------------------------------------------------
# Base de datos (SQLite inicial)
# ---------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}


# ---------------------------------------------------------------------------
# Contraseñas
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ---------------------------------------------------------------------------
# Idioma y zona horaria (Argentina)
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "es-ar"
TIME_ZONE = "America/Argentina/Mendoza"
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Archivos estáticos y multimedia
# ---------------------------------------------------------------------------
STATIC_URL = "static/"
STATICFILES_DIRS = [
    BASE_DIR / "static",
]
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
WHITENOISE_MANIFEST_STRICT = False


MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ---------------------------------------------------------------------------
# Negocio
# ---------------------------------------------------------------------------
# Productos con stock igual o menor a este valor se marcan en rojo en el admin.
STOCK_BAJO_UMBRAL = 2
MONEDA = "ARS"


# ---------------------------------------------------------------------------
# Mercado Pago (Checkout Pro)
# ---------------------------------------------------------------------------
MERCADOPAGO_PUBLIC_KEY = os.environ.get("MERCADOPAGO_PUBLIC_KEY", "")
MERCADOPAGO_ACCESS_TOKEN = os.environ.get("MERCADOPAGO_ACCESS_TOKEN", "")
MERCADOPAGO_WEBHOOK_SECRET = os.environ.get("MERCADOPAGO_WEBHOOK_SECRET", "")


# ---------------------------------------------------------------------------
# GOcuotas (API Redirect V1 - Débito en cuotas)
# ---------------------------------------------------------------------------
GOCUOTAS_ENV = os.getenv("GOCUOTAS_ENV", "sandbox").strip().lower() or "sandbox"
GOCUOTAS_EMAIL = os.getenv("GOCUOTAS_EMAIL", "").strip()
GOCUOTAS_SANDBOX_API_KEY = os.getenv("GOCUOTAS_SANDBOX_API_KEY", "").strip()
GOCUOTAS_PROD_API_KEY = os.getenv("GOCUOTAS_PROD_API_KEY", "").strip()

GOCUOTAS_URLS = {
    "sandbox": "https://sandbox.gocuotas.com/api_redirect/v1",
    "prod": "https://www.gocuotas.com/api_redirect/v1",
}
GOCUOTAS_BASE_URL = GOCUOTAS_URLS.get(GOCUOTAS_ENV, GOCUOTAS_URLS["sandbox"])
GOCUOTAS_API_KEY = (
    GOCUOTAS_PROD_API_KEY if GOCUOTAS_ENV == "prod" else GOCUOTAS_SANDBOX_API_KEY
)


# ---------------------------------------------------------------------------
# EnvioPack (logística y envíos)
# ---------------------------------------------------------------------------
ENVIOPACK_API_KEY = os.getenv("ENVIOPACK_API_KEY", "")
ENVIOPACK_SECRET_KEY = os.getenv("ENVIOPACK_SECRET_KEY", "")


# ---------------------------------------------------------------------------
# Correo Argentino - API MiCorreo (logística y envíos)
# ---------------------------------------------------------------------------
MICORREO_ENV = os.getenv("MICORREO_ENV", "test").strip().lower() or "test"
MICORREO_USER = os.getenv("MICORREO_USER", "").strip()
MICORREO_PASSWORD = os.getenv("MICORREO_PASSWORD", "").strip()
MICORREO_CUSTOMER_ID = os.getenv("MICORREO_CUSTOMER_ID", "0002017156").strip() or "0002017156"
MICORREO_ORIGIN_CP = os.getenv("MICORREO_ORIGIN_CP", "5570").strip() or "5570"

MICORREO_URLS = {
    "test": "https://apitest.correoargentino.com.ar/micorreo/v1",
    "prod": "https://api.correoargentino.com.ar/micorreo/v1",
}
MICORREO_BASE_URL = MICORREO_URLS.get(MICORREO_ENV, MICORREO_URLS["test"])

# Alias heredados por compatibilidad
CORREO_ARG_ENTORNO = os.getenv("CORREO_ARG_ENTORNO", MICORREO_ENV)
CORREO_ARG_USUARIO = os.getenv("CORREO_ARG_USUARIO", MICORREO_USER)
CORREO_ARG_CONTRASEÑA = os.getenv("CORREO_ARG_CONTRASEÑA", MICORREO_PASSWORD)


# ---------------------------------------------------------------------------
# Datos Bancarios (Transferencia Bancaria)
# ---------------------------------------------------------------------------
BANCO_TITULAR = os.getenv("BANCO_TITULAR", "Fotografía Vitale").strip()
BANCO_ALIAS = os.getenv("BANCO_ALIAS", "mauriciovitale.mp").strip()
BANCO_CBU = os.getenv("BANCO_CBU", "Consultar por WhatsApp").strip()
BANCO_NOMBRE = os.getenv("BANCO_NOMBRE", "Cuenta Bancaria / Mercado Pago").strip()


# ---------------------------------------------------------------------------
# Autenticación de Usuarios
# ---------------------------------------------------------------------------
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "perfil"
LOGOUT_REDIRECT_URL = "inicio"


# ---------------------------------------------------------------------------
# Notificaciones automáticas por WhatsApp (Alertas comerciales)
# ---------------------------------------------------------------------------
# URL del endpoint de la API de WhatsApp (ej. Meta Cloud API, Twilio, UltraMsg, o webhook propio)
WHATSAPP_API_URL = os.environ.get("WHATSAPP_API_URL", "")
# Token de autenticación Bearer de la API (Meta Cloud API / Twilio Auth / etc.)
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
# Número de WhatsApp del negocio donde se reciben los avisos (código de país + número, sin + ni guiones)
WHATSAPP_BUSINESS_NUMBER = os.environ.get("WHATSAPP_BUSINESS_NUMBER", "5492634779824")
# ID del número telefónico en Meta Cloud API (opcional, requerido si se usa Meta Cloud API)
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")


# ---------------------------------------------------------------------------
# Django Jazzmin (Estética y configuración del Panel de Administración)
# ---------------------------------------------------------------------------
JAZZMIN_SETTINGS = {
    "site_title": "Vitale Admin",
    "site_header": "Fotografía Vitale",
    "site_brand": "Panel Vitale",
    "welcome_sign": "Bienvenido a la administración de Fotografía Vitale",
    "show_ui_builder": True,
}

JAZZMIN_UI_TWEAKS = {
    "theme": "darkly",
    "default_theme_mode": "dark",
    "navbar": "navbar-dark",
    "sidebar": "sidebar-dark-danger",
    "accent": "accent-danger",
    "brand_colour": "navbar-dark",
}



