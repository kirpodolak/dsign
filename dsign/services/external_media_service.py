import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple, Dict, Any
from urllib.parse import urlparse

import requests


@dataclass(frozen=True)
class ExternalMediaInfo:
    provider: str  # 'rutube' | 'vkvideo' | 'unknown'
    title: Optional[str]
    page_url: str
    thumbnail_url: Optional[str]
    resolved_url: Optional[str]
    http_headers: Optional[Dict[str, str]]


class ExternalMediaService:
    """
    Resolve and cache external media (Rutube / VK Video). Gallery/metadata use yt-dlp in-process;
    playback uses ``ytdl://`` for VK and Rutube so MPV resolves streams on the signage device.
    """

    def __init__(self, db_session, thumbnail_folder: str, logger):
        # normalize db session object (may be db or db.session)
        self.db_session = getattr(db_session, "session", db_session)
        self.logger = logger
        self.thumbnail_folder = Path(thumbnail_folder)
        self.thumbnail_folder.mkdir(parents=True, exist_ok=True)
        self._thumb_dir = self.thumbnail_folder / "external"
        self._thumb_dir.mkdir(parents=True, exist_ok=True)

    def sanitize_mpv_http_headers(
        self,
        headers: Optional[Dict[str, Any]],
        *,
        page_url: Optional[str] = None,
        stream_url: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Normalize + sanitize HTTP headers for MPV.

        Key goals:
        - avoid duplicated headers with different casing (e.g. Referer + referer)
        - keep a small allowlist to avoid CDN 4xx on browser-ish headers
        - ensure a single canonical Referer (VK/Rutube CDNs often require it)
        - optionally set Origin derived from page_url
        """
        if not isinstance(headers, dict):
            headers = {}

        # Omit accept-language: commas in values (e.g. ru,en;q=0.9) break mpv stream-lavf-o parsing.
        allow = {"user-agent", "referer", "origin", "accept", "cookie"}
        out_lc: Dict[str, str] = {}
        for k, v in headers.items():
            if k is None or v is None:
                continue
            ks = str(k).strip()
            vs = str(v).strip()
            if not ks or not vs:
                continue
            kl = ks.lower()
            if kl not in allow:
                continue
            # Keep first value; do not allow multiple variants of same header.
            out_lc.setdefault(kl, vs)

        prov = (str(provider or "").strip().lower() if provider is not None else "")
        su = (str(stream_url or "").strip().lower() if stream_url is not None else "")
        is_rutube_cdn = (prov == "rutube") and (
            "river-" in su or ".rtbcdn.ru/" in su or "rtbcdn.ru/" in su
        )

        # NOTE: Providers differ a lot in how strict their CDNs are about Referer/Origin.
        # - VK/OKCDN frequently requires Referer; without it ffmpeg opens can return HTTP 400.
        # - Rutube CDN behavior changes over time; empirically, `river-*.rutube.ru` often expects
        #   Rutube page-level Referer/Origin (matches browser behavior and curl/ffmpeg repros).
        want_synth_ref = False
        if prov == "vkvideo":
            want_synth_ref = True
        elif prov == "rutube":
            want_synth_ref = True
        elif "okcdn.ru" in su or "vkvd" in su:
            want_synth_ref = True

        # Prefer page URL as referer for VK/Rutube (and OKCDN).
        if want_synth_ref and page_url and "referer" not in out_lc:
            out_lc["referer"] = str(page_url)

        # Some CDNs want Origin that matches referer origin (VK/Rutube/OKCDN).
        if want_synth_ref and page_url and "origin" not in out_lc:
            try:
                p = urlparse(str(page_url))
                if p.scheme and p.netloc:
                    out_lc["origin"] = f"{p.scheme}://{p.netloc}"
            except Exception:
                pass

        # Keep headers minimal for CDN fetches: mpv/ffmpeg already diverges from browsers and some
        # CDNs get picky about "browser-ish" accept lists. Empirically, Rutube CDN works with `*/*`.
        if is_rutube_cdn:
            out_lc["accept"] = "*/*"
        else:
            out_lc.setdefault("accept", "*/*")

        # Drop only absurdly large cookie blobs (yt-dlp edge cases). VK/Rutube often need the
        # full cookie set for CDN auth; rely on short URL refresh TTL instead of truncating.
        ck = out_lc.get("cookie")
        if ck and len(ck) > 32768:
            out_lc.pop("cookie", None)

        # Convert to conventional header casing for mpv `http-header-fields`.
        canonical = {
            "user-agent": "User-Agent",
            "referer": "Referer",
            "origin": "Origin",
            "accept": "Accept",
            "cookie": "Cookie",
        }
        out: Dict[str, str] = {}
        for kl, val in out_lc.items():
            out[canonical.get(kl, kl)] = val
        return out

    def _normalize_playback_headers(
        self,
        headers: Optional[Dict[str, Any]],
        *,
        page_url: Optional[str] = None,
        stream_url: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> Dict[str, str]:
        """Playback-time alias for `sanitize_mpv_http_headers` (used by `ensure_fresh_playback`)."""
        return self.sanitize_mpv_http_headers(
            headers,
            page_url=page_url,
            stream_url=stream_url,
            provider=provider,
        )

    # -----------------------
    # Provider identification
    # -----------------------
    _DIRECT_MEDIA_RE = re.compile(
        r"\.(?:mp4|m4v|webm|mkv|mov|avi|m3u8|mpd|mp3|wav|ogg|oga|flac|m4a|aac|opus)(?:$|[?#])",
        re.IGNORECASE,
    )
    _YTDLP_VIDEO_HOSTS = ("youtube.com/", "youtu.be/", "vimeo.com/", "dailymotion.com/", "ok.ru/video")

    def detect_provider(self, url: str) -> str:
        u = (url or "").strip().lower()
        if "rutube.ru/" in u:
            return "rutube"
        if "vkvideo.ru/" in u or "vk.com/video" in u or "vkvideo.ru/video" in u:
            return "vkvideo"
        return "unknown"

    def should_treat_as_webpage(self, url: str, media_type: Optional[str] = None) -> bool:
        mt = str(media_type or "").strip().lower()
        if mt in ("web", "webpage"):
            return True
        u = (url or "").strip().lower()
        if not u.startswith(("http://", "https://")):
            return False
        if self.detect_provider(u) != "unknown":
            return False
        if any(host in u for host in self._YTDLP_VIDEO_HOSTS):
            return False
        if self._DIRECT_MEDIA_RE.search(u):
            return False
        return True

    def normalize_url(self, url: str) -> str:
        raw = (url or "").strip()
        if not raw:
            return ""

        # Accept "Code for embedding" (<iframe ... src="...">) pasted from VK/Rutube UI.
        m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', raw, flags=re.IGNORECASE)
        if m:
            raw = (m.group(1) or "").strip()

        # Normalize Rutube embed -> canonical video page URL.
        # Example: https://rutube.ru/play/embed/<id>/  -> https://rutube.ru/video/<id>/
        m = re.search(r"rutube\.ru/(?:play/)?embed/([0-9a-f]{16,})", raw, flags=re.IGNORECASE)
        if m:
            vid = m.group(1)
            return f"https://rutube.ru/video/{vid}/"

        # Normalize VK embed -> canonical page URL (best-effort).
        # Example: https://vkvideo.ru/video_ext.php?oid=-..&id=.. -> https://vkvideo.ru/video<oid>_<id>
        m = re.search(r"vkvideo\.ru/video_ext\.php\?([^#]+)", raw, flags=re.IGNORECASE)
        if m:
            qs = m.group(1)
            oid = None
            vid = None
            for part in qs.split("&"):
                if part.startswith("oid="):
                    oid = part.split("=", 1)[1]
                elif part.startswith("id="):
                    vid = part.split("=", 1)[1]
            if oid and vid:
                return f"https://vkvideo.ru/video{oid}_{vid}"

        return raw

    def _parse_ext_key(self, key: str) -> Optional[int]:
        m = re.match(r"^ext-(\d+)$", (key or "").strip())
        if not m:
            return None
        try:
            return int(m.group(1))
        except Exception:
            return None

    # -----------------------
    # Metadata resolution
    # -----------------------
    def _yt_dlp_extract(self, url: str) -> Dict[str, Any]:
        """
        Use yt-dlp python package to extract metadata and a playable URL.
        """
        try:
            from yt_dlp import YoutubeDL
        except Exception as e:
            raise RuntimeError("yt-dlp is not installed") from e

        # Keep it conservative for low-power devices: metadata-only, no downloads.
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 10,
            "retries": 2,
            "cachedir": False,
        }

        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise RuntimeError("yt-dlp returned invalid info")
            # Some extractors return a wrapper with entries.
            if "entries" in info and isinstance(info.get("entries"), list) and info["entries"]:
                entry = info["entries"][0]
                if isinstance(entry, dict):
                    info = entry
            return info

    def resolve_info(self, url: str) -> ExternalMediaInfo:
        url = self.normalize_url(url)
        provider = self.detect_provider(url)

        title = None
        thumb = None
        resolved = None
        http_headers: Optional[Dict[str, str]] = None

        try:
            info = self._yt_dlp_extract(url)
            title = info.get("title") or info.get("fulltitle")
            thumb = info.get("thumbnail")
            # Prefer a direct URL when available.
            resolved = info.get("url")
            # Some extractors populate `formats`.
            if not resolved and isinstance(info.get("formats"), list) and info["formats"]:
                best = None
                for f in info["formats"]:
                    if not isinstance(f, dict):
                        continue
                    # Prefer combined A/V if possible, otherwise take best video.
                    if f.get("vcodec") != "none" and f.get("acodec") != "none":
                        best = f
                        break
                    if best is None and f.get("vcodec") != "none":
                        best = f
                if best:
                    resolved = best.get("url")

            # Some providers require HTTP headers for playback (User-Agent/Referer/Cookie).
            # yt-dlp exposes these in `http_headers`.
            if isinstance(info.get("http_headers"), dict):
                http_headers = {str(k): str(v) for k, v in info["http_headers"].items() if v is not None}
        except Exception as e:
            # Graceful fallback: still store the page URL and show as external media without thumb.
            self.logger.warning(
                "External media metadata resolution failed (fallback to URL only)",
                extra={"url": url, "provider": provider, "error": str(e)},
            )

        return ExternalMediaInfo(
            provider=provider,
            title=title,
            page_url=url,
            thumbnail_url=thumb,
            resolved_url=resolved,
            http_headers=http_headers,
        )

    # -----------------------
    # Thumbnail caching
    # -----------------------
    def _thumb_path_for(self, media_id: int) -> Path:
        return self._thumb_dir / f"ext-{media_id}.jpg"

    def _download_thumb(self, url: str, dest: Path) -> bool:
        try:
            resp = requests.get(url, timeout=10, stream=True)
            if resp.status_code != 200:
                return False
            # limit: 5MB
            max_bytes = 5 * 1024 * 1024
            read = 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    read += len(chunk)
                    if read > max_bytes:
                        return False
                    f.write(chunk)
            return dest.exists() and dest.stat().st_size > 0
        except Exception:
            return False

    # -----------------------
    # DB operations
    # -----------------------
    def _fetch_page_title(self, url: str) -> Optional[str]:
        try:
            resp = requests.get(url, timeout=8, stream=True)
            if resp.status_code != 200:
                return None
            raw = b""
            for chunk in resp.iter_content(chunk_size=16384):
                raw += chunk
                if len(raw) >= 65536:
                    break
            resp.close()

            ctype = str(resp.headers.get("Content-Type") or "")
            m_cs = re.search(r"charset=([a-zA-Z0-9._-]+)", ctype, flags=re.IGNORECASE)
            if not m_cs:
                m_cs = re.search(rb'<meta[^>]+charset=["\']?([a-zA-Z0-9._-]+)', raw[:8192], flags=re.IGNORECASE)
            # requests defaults text/html without charset to ISO-8859-1, which breaks UTF-8 titles.
            encoding = m_cs.group(1).decode("ascii", errors="ignore") if m_cs else "utf-8"
            try:
                text = raw.decode(encoding, errors="replace")
            except (LookupError, UnicodeDecodeError):
                text = raw.decode("utf-8", errors="replace")

            m = re.search(r"<title[^>]*>(.*?)</title>", text, flags=re.IGNORECASE | re.DOTALL)
            if m:
                title = re.sub(r"\s+", " ", m.group(1)).strip()
                return title[:250] or None
        except Exception:
            pass
        return None

    def get_or_create(self, url: str, media_type: Optional[str] = None) -> Tuple["ExternalMedia", bool]:
        from dsign.models import ExternalMedia

        url = self.normalize_url(url)
        if not url:
            raise ValueError("URL is required")

        if self.should_treat_as_webpage(url, media_type):
            existing = self.db_session.query(ExternalMedia).filter_by(url=url).first()
            if existing:
                if str(existing.provider or "").lower() != "webpage":
                    existing.provider = "webpage"
                    if not existing.title:
                        existing.title = self._fetch_page_title(url) or urlparse(url).netloc or url
                    existing.last_checked_at = int(time.time())
                    self.db_session.commit()
                return existing, False
            now = int(time.time())
            title = self._fetch_page_title(url) or urlparse(url).netloc or url
            row = ExternalMedia(
                url=url,
                provider="webpage",
                title=title,
                last_checked_at=now,
            )
            self.db_session.add(row)
            self.db_session.commit()
            return row, True

        existing = self.db_session.query(ExternalMedia).filter_by(url=url).first()
        if existing:
            return existing, False

        info = self.resolve_info(url)
        now = int(time.time())
        row = ExternalMedia(
            url=info.page_url,
            provider=info.provider,
            title=info.title,
            thumbnail_url=info.thumbnail_url,
            resolved_url=info.resolved_url,
            resolved_at=now if info.resolved_url else None,
            http_headers=info.http_headers,
            last_checked_at=now,
        )
        self.db_session.add(row)
        self.db_session.commit()

        # Best-effort thumbnail download.
        try:
            if info.thumbnail_url:
                dest = self._thumb_path_for(row.id)
                if not dest.exists():
                    self._download_thumb(info.thumbnail_url, dest)
        except Exception:
            pass

        return row, True

    def delete_by_key(self, key: str) -> bool:
        from dsign.models import ExternalMedia

        media_id = self._parse_ext_key(key)
        if media_id is None:
            return False

        row = self.db_session.query(ExternalMedia).get(media_id)
        if not row:
            return False

        # Also remove cached thumbnail (best-effort).
        try:
            p = self._thumb_path_for(media_id)
            if p.exists():
                p.unlink()
        except Exception:
            pass

        self.db_session.delete(row)
        self.db_session.commit()
        return True

    def get_by_key(self, key: str) -> Optional["ExternalMedia"]:
        from dsign.models import ExternalMedia

        media_id = self._parse_ext_key(key)
        if media_id is None:
            return None
        return self.db_session.query(ExternalMedia).get(media_id)

    def ensure_fresh_resolved_url(self, row: "ExternalMedia", max_age_sec: int = 3600) -> str:
        """
        Return a URL that MPV can play without ytdl. Refresh periodically.

        Use ``max_age_sec=0`` to always re-run yt-dlp (used before MPV playback for signed CDNs).
        """
        now = int(time.time())
        prov = str(getattr(row, "provider", "") or "").strip().lower()
        # VK/Rutube CDN URLs are signed (srcIp, expires, sig). Caching them for an hour reuses
        # URLs bound to yt-dlp's egress IP and breaks playback from the Pi (HTTP 400).
        effective_max = int(max_age_sec)
        if prov in ("vkvideo", "rutube") and effective_max > 0:
            effective_max = min(effective_max, 90)
        if (
            row.resolved_url
            and row.resolved_at
            and effective_max > 0
            and (now - int(row.resolved_at)) < effective_max
        ):
            return row.resolved_url

        info = self.resolve_info(row.url)
        row.provider = info.provider
        row.title = info.title or row.title
        row.thumbnail_url = info.thumbnail_url or row.thumbnail_url
        row.last_checked_at = now
        if info.resolved_url:
            row.resolved_url = info.resolved_url
            row.resolved_at = now
        if info.http_headers:
            row.http_headers = info.http_headers

        self.db_session.add(row)
        self.db_session.commit()

        # Cache thumbnail best-effort.
        try:
            if row.thumbnail_url:
                dest = self._thumb_path_for(row.id)
                if not dest.exists():
                    self._download_thumb(row.thumbnail_url, dest)
        except Exception:
            pass

        return row.resolved_url or row.url

    def ensure_fresh_playback(self, row: "ExternalMedia", max_age_sec: int = 3600) -> Dict[str, Any]:
        """
        Return playback details for MPV: {"url": ..., "http_headers": {...}}.

        Pass ``max_age_sec=0`` to always run yt-dlp again before playback. That is required for
        VK/Rutube when the server resolves media on a different egress than MPV on the device:
        signed CDN URLs embed the resolver's client IP and fail with HTTP 400 if reused.

        For VK Video and Rutube, prefer ``ytdl://<canonical page URL>`` so MPV's yt-dlp hook resolves
        streams on the playback device. CDN URLs resolved on the Flask host often embed that host's
        IP in signatures or omit cookies needed for segment fetches — playback then fails on the Pi.

        Rows created before provider detection was reliable may have ``provider='unknown'`` while
        still pointing at a VK/Rutube page URL. Infer from ``page_url`` in that case and persist
        the corrected provider so we never feed MPV a server-resolved CDN URL for those sites.
        """
        page_url = str(getattr(row, "url", "") or "").strip()
        db_provider = str(getattr(row, "provider", "") or "").strip().lower()
        url_provider = self.detect_provider(page_url) if page_url else "unknown"
        # Prefer URL-based detection (canonical vk/rutube links); fall back to stored value.
        provider = url_provider if url_provider != "unknown" else (db_provider or "unknown")

        # VK / Rutube: resolve via mpv's ytdl_hook on the signage device (same network egress as playback).
        if provider in ("vkvideo", "rutube") and page_url.startswith(("http://", "https://")):
            if db_provider != provider:
                try:
                    row.provider = provider
                    self.db_session.add(row)
                    self.db_session.commit()
                except Exception:
                    try:
                        self.db_session.rollback()
                    except Exception:
                        pass
            return {"url": f"ytdl://{page_url}", "http_headers": {}}

        url = self.ensure_fresh_resolved_url(row, max_age_sec=max_age_sec)
        headers: Dict[str, Any] = {}
        try:
            headers = dict(row.http_headers or {})
        except Exception:
            headers = {}

        safe = self._normalize_playback_headers(
            headers,
            page_url=page_url,
            stream_url=str(url or ""),
            provider=provider,
        )
        return {"url": url, "http_headers": safe}

    def get_cached_thumbnail_path(self, key: str) -> Optional[Path]:
        media_id = self._parse_ext_key(key)
        if media_id is None:
            return None
        p = self._thumb_path_for(media_id)
        return p if p.exists() else None