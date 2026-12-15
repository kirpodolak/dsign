import os


def _dsign_pwent():
    try:
        import pwd
        return pwd.getpwnam("dsign")
    except (ImportError, KeyError):
        return None


class PlaybackConstants:
    VIDEO_EXTENSIONS = (".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v")
    AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg", ".oga", ".flac", ".m4a", ".aac", ".opus")
    DEFAULT_LOGO = "idle_logo.jpg"
    SOCKET_PATH = "/var/lib/dsign/mpv/socket"
    SOCKET_DIR = os.path.dirname(SOCKET_PATH)
    DEFAULT_RESOLUTION = "1920x1080"
    DEFAULT_ASPECT_RATIO = "16:9"
    LABWC_CONFIG_DIR = "/var/lib/dsign/labwc"
    COMPOSITOR_SYSTEMD_UNIT = "dsign-compositor.service"
    LOGO_SYSTEMD_UNIT = "dsign-logo.service"
    MPV_SYSTEMD_UNIT = "dsign-mpv.service"
    MPV_WAYLAND_SYSTEMD_UNIT = MPV_SYSTEMD_UNIT

    VK_YTDL_FORMAT = (
        "best[height<=1080][acodec!=none]/"
        "bestvideo[height<=1080]+bestaudio/"
        "best[height<=1080]"
    )
    MAX_RETRIES = 3
    RETRY_DELAY = 5.0
    RETRY_DELAY_TRANSPORT_SEC = (0.15, 0.35, 0.75)
    SOCKET_TIMEOUT = 10.0

    @classmethod
    def display_backend(cls) -> str:
        return "wayland"

    @classmethod
    def is_wayland_backend(cls) -> bool:
        return True

    @classmethod
    def mpv_backend_label(cls) -> str:
        return "Wayland/gpu"

    @classmethod
    def mpv_systemd_unit(cls) -> str:
        explicit = (os.getenv("DSIGN_MPV_UNIT") or "").strip()
        return explicit or cls.MPV_SYSTEMD_UNIT

    @classmethod
    def dsign_uid(cls) -> int:
        entry = _dsign_pwent()
        if entry is not None:
            return int(entry.pw_uid)
        return int(os.getenv("DSIGN_UID") or "1000")

    @classmethod
    def dsign_home(cls) -> str:
        entry = _dsign_pwent()
        if entry is not None:
            return str(entry.pw_dir)
        return os.getenv("DSIGN_HOME") or "/var/lib/dsign"

    @classmethod
    def xdg_runtime_dir(cls) -> str:
        explicit = (os.getenv("XDG_RUNTIME_DIR") or "").strip()
        if explicit:
            return explicit
        return f"/run/user/{cls.dsign_uid()}"

    @classmethod
    def wayland_display(cls) -> str:
        return (os.getenv("WAYLAND_DISPLAY") or "wayland-0").strip() or "wayland-0"

    @classmethod
    def wayland_env(cls) -> dict:
        env = dict(cls.MPV_ENV)
        env["WAYLAND_DISPLAY"] = cls.wayland_display()
        env["XDG_RUNTIME_DIR"] = cls.xdg_runtime_dir()
        env["HOME"] = cls.dsign_home()
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={env['XDG_RUNTIME_DIR']}/bus"
        env.pop("DISPLAY", None)
        return env

    MPV_ENV = {
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "HOME": "/var/lib/dsign",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "LIBVA_DRIVER_NAME": "iHD",
        "GST_VAAPI_ALL_DRIVERS": "1",
    }
