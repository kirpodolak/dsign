import os
from pathlib import Path
from socket import gethostbyname, gethostname


def _load_secret_key() -> str:
    env_key = (os.getenv("SECRET_KEY") or "").strip()
    if env_key:
        return env_key
    key_file = Path(os.getenv("DSIGN_SECRET_KEY_FILE", "/var/lib/dsign/config/secret_key"))
    try:
        if key_file.is_file():
            value = key_file.read_text(encoding="utf-8").strip()
            if value:
                return value
    except OSError:
        pass
    return "dsign-dev-only-insecure-key"


class Config:
    try:
        current_ip = gethostbyname(gethostname())
    except OSError:
        current_ip = "127.0.0.1"

    extra_origins = os.getenv("EXTRA_CORS_ORIGINS", "").split(",") if os.getenv("EXTRA_CORS_ORIGINS") else []

    BASE_DIR = Path(__file__).parent.parent
    STATIC_FOLDER = str(BASE_DIR / "static")

    DB_PATH = os.getenv("DSIGN_DB_PATH", "/var/lib/dsign/database.db")
    SETTINGS_FILE = os.getenv("DSIGN_SETTINGS_FILE", "/var/lib/dsign/settings.json")
    UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "/var/lib/dsign/media")
    MEDIA_ROOT = UPLOAD_FOLDER
    MEDIA_URL = "/media/"
    SCREENSHOT_DIR = UPLOAD_FOLDER

    IDLE_LOGO = "idle_logo.jpg"
    DEFAULT_LOGO = IDLE_LOGO
    DEFAULT_LOGO_PATH = str(Path(UPLOAD_FOLDER) / IDLE_LOGO)

    LOG_DIR = os.getenv("DSIGN_LOG_DIR", "/var/log/dsign")
    THUMBNAIL_FOLDER = os.path.join(UPLOAD_FOLDER, "thumbnails")
    THUMBNAIL_URL = "/media/thumbnails"
    M3U_EXPORT_DIR = os.path.join(STATIC_FOLDER, "playlists")

    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    os.makedirs(THUMBNAIL_FOLDER, exist_ok=True)
    os.makedirs(M3U_EXPORT_DIR, exist_ok=True)

    SECRET_KEY = _load_secret_key()

    MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
    MAX_CONTENT_LENGTH = MAX_UPLOAD_BYTES
    MAX_LOGO_SIZE = 10 * 1024 * 1024
    MAX_IMAGE_SIZE = 5 * 1024 * 1024
    MAX_VIDEO_SIZE = MAX_UPLOAD_BYTES

    ALLOWED_LOGO_EXTENSIONS = {"jpg", "png", "jpeg"}
    ALLOWED_LOGO_TYPES = ["image/jpeg", "image/png"]
    ALLOWED_EXTENSIONS = {
        "jpg", "jpeg", "png", "gif",
        "mp4", "avi", "webm", "mov", "mkv", "m4v",
        "mp3", "wav", "ogg", "oga", "flac", "m4a", "aac", "opus",
    }

    SESSION_COOKIE_NAME = "dsign_session"
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = 86400
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    REMEMBER_COOKIE_SAMESITE = "Lax"

    CORS_SUPPORTS_CREDENTIALS = True
    SOCKETIO_CORS_ALLOWED_ORIGINS = "*"
    SOCKETIO_ASYNC_MODE = os.getenv("SOCKETIO_ASYNC_MODE", "threading")
    SOCKETIO_PING_INTERVAL = int(os.getenv("DSIGN_SOCKETIO_PING_INTERVAL", "25"))
    SOCKETIO_PING_TIMEOUT = int(os.getenv("DSIGN_SOCKETIO_PING_TIMEOUT", "60"))
    SOCKETIO_ENGINEIO_DEBUG = os.getenv("DSIGN_SOCKETIO_ENGINEIO_DEBUG", "false").lower() == "true"

    DEBUG = os.getenv("FLASK_ENV", "production").lower() == "development"

    SQLALCHEMY_DATABASE_URI = f"sqlite:///{DB_PATH}"
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    PROCESS_TIMEOUT = 5
    MPV_GRACE_PERIOD = 0.5

    AUTO_TRANSCODE_VIDEOS = os.getenv("DSIGN_AUTO_TRANSCODE_VIDEOS", "false").lower() == "true"
    TRANSCODE_TARGET_RESOLUTION = os.getenv("DSIGN_TRANSCODE_TARGET_RESOLUTION", "1920x1080")
    TRANSCODE_TARGET_FPS = int(os.getenv("DSIGN_TRANSCODE_TARGET_FPS", "25"))

    CORS_ORIGINS = [
        "http://localhost:5000",
        "http://127.0.0.1:5000",
        f"http://{current_ip}:5000",
        *[x.strip() for x in extra_origins if x.strip()],
    ]


config = Config()

UPLOAD_FOLDER = config.UPLOAD_FOLDER
STATIC_FOLDER = config.STATIC_FOLDER
IDLE_LOGO = config.IDLE_LOGO
SECRET_KEY = config.SECRET_KEY
DEBUG = config.DEBUG
SQLALCHEMY_DATABASE_URI = config.SQLALCHEMY_DATABASE_URI
ALLOWED_EXTENSIONS = config.ALLOWED_EXTENSIONS
ALLOWED_LOGO_EXTENSIONS = config.ALLOWED_LOGO_EXTENSIONS
MAX_CONTENT_LENGTH = config.MAX_CONTENT_LENGTH
MAX_UPLOAD_BYTES = config.MAX_UPLOAD_BYTES
CORS_SUPPORTS_CREDENTIALS = config.CORS_SUPPORTS_CREDENTIALS
THUMBNAIL_FOLDER = config.THUMBNAIL_FOLDER
THUMBNAIL_URL = config.THUMBNAIL_URL
M3U_EXPORT_DIR = config.M3U_EXPORT_DIR
MEDIA_ROOT = config.MEDIA_ROOT
MEDIA_URL = config.MEDIA_URL

__all__ = [
    "config",
    "Config",
    "UPLOAD_FOLDER",
    "STATIC_FOLDER",
    "IDLE_LOGO",
    "SECRET_KEY",
    "DEBUG",
    "SQLALCHEMY_DATABASE_URI",
    "ALLOWED_EXTENSIONS",
    "ALLOWED_LOGO_EXTENSIONS",
    "MAX_CONTENT_LENGTH",
    "MAX_UPLOAD_BYTES",
    "CORS_SUPPORTS_CREDENTIALS",
    "BASE_DIR",
    "THUMBNAIL_FOLDER",
    "THUMBNAIL_URL",
    "M3U_EXPORT_DIR",
    "MEDIA_ROOT",
    "MEDIA_URL",
    "MAX_LOGO_SIZE",
    "MAX_IMAGE_SIZE",
    "MAX_VIDEO_SIZE",
    "ALLOWED_LOGO_TYPES",
]
