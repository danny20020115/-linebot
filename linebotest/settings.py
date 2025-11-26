import os
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent

# 指定專案根目錄的 .env，避免讀到錯誤位置
load_dotenv(BASE_DIR / ".env", override=True)



# ---- 基本設定 ---------------------------------------------------------------

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-only-secret-key")
DEBUG = True
ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "testapp",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "linebotest.urls"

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

WSGI_APPLICATION = "linebotest.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hant"
TIME_ZONE = "Asia/Taipei"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ---- LINE / OpenAI 設定（從 .env 讀）---------------------------------------

def _clean(s: str) -> str:
    """去掉多餘空白與引號，避免金鑰被截斷或包含引號。"""
    return (s or "").strip().strip('"').strip("'")


LINE_CHANNEL_ACCESS_TOKEN = _clean(os.getenv("LINE_CHANNEL_ACCESS_TOKEN"))
LINE_CHANNEL_SECRET = _clean(os.getenv("LINE_CHANNEL_SECRET"))
OPENAI_API_KEY = _clean(os.getenv("OPENAI_API_KEY"))
OPENAI_MODEL = _clean(os.getenv("OPENAI_MODEL") or "gpt-4o-mini")

# 啟動時做最小診斷（不暴露完整金鑰）
print(
    "[settings] OPENAI_API_KEY len:",
    len(OPENAI_API_KEY),
    "head:",
    OPENAI_API_KEY[:8] if OPENAI_API_KEY else "",
    "tail:",
    OPENAI_API_KEY[-6:] if OPENAI_API_KEY else "",
)
