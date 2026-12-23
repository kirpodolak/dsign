"""PDF presenter: renders PDF pages to images and builds a kiosk viewer page.

The viewer is a self-contained HTML file opened by Chrome kiosk (via
WebViewer) — no server routes or auth needed. Two flip modes:

- auto: pages advance every `interval` seconds;
- click: a presenter clicker (USB HID keyboard: PageUp/PageDown/arrows/
  space/enter) or mouse/touch flips pages.

Only the first page is rendered synchronously (so playback starts
immediately); the remaining pages render in a background thread and the
viewer retries a page image if it is not there yet.
"""

import html
import hashlib
import json
import os
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

VIEWER_DIR = Path("/run/dsign/pdf-presenter")
PREVIEW_DIR = Path("/run/dsign/pdf-preview")
RENDER_DPI = 110
VALID_MODES = ("auto", "click")

_count_cache: Dict[str, int] = {}
_render_in_progress: set = set()
_render_lock = threading.Lock()

_advance_token: Optional[str] = None
_advance_event = threading.Event()
_retreat_event = threading.Event()
_ping_times: Dict[str, float] = {}


def note_ping(token: str) -> None:
    """Viewer heartbeat: records the last ping for the current item token."""
    if token and token == _advance_token:
        if len(_ping_times) > 16:
            _ping_times.clear()
        _ping_times[token] = time.monotonic()


def ping_age(token: str) -> float:
    """Seconds since the viewer's last ping (inf when never)."""
    ts = _ping_times.get(str(token or ""))
    return float("inf") if ts is None else time.monotonic() - ts


def resolve_on_disk(path: str) -> str:
    """Resolve a stored file name to the actual on-disk name.

    Names that travelled through browsers / macOS can differ in Unicode
    normalization (NFC vs NFD) from what the filesystem holds — ext4 treats
    them as different files, so an exact open fails with FileNotFoundError.
    """
    path = str(path or "")
    if not path or os.path.exists(path):
        return path
    directory = os.path.dirname(path) or "."
    wanted = unicodedata.normalize("NFC", os.path.basename(path))
    try:
        for name in os.listdir(directory):
            if unicodedata.normalize("NFC", name) == wanted:
                return os.path.join(directory, name)
    except OSError:
        pass
    return path


def arm_signals(token: str):
    """Arm one-shot end-of-deck signals for the currently playing PDF:
    advance (past the last page) and retreat (back from the first page)."""
    global _advance_token
    _advance_token = str(token or "")
    _advance_event.clear()
    _retreat_event.clear()
    return _advance_event, _retreat_event


def new_advance(token: str) -> threading.Event:
    """Backward-compatible: arm only the advance signal."""
    return arm_signals(token)[0]


def trigger_advance(token: str) -> bool:
    """Called by the kiosk viewer (via the local API) when the deck ends."""
    if _advance_token and token == _advance_token:
        _advance_event.set()
        return True
    return False


def trigger_retreat(token: str) -> bool:
    """Called by the kiosk viewer when the user steps back from page 1."""
    if _advance_token and token == _advance_token:
        _retreat_event.set()
        return True
    return False


def is_pdf(path: str) -> bool:
    return str(path or "").lower().rsplit(".", 1)[-1] == "pdf"


def _fitz():
    try:
        import fitz  # PyMuPDF
        return fitz
    except Exception:
        return None


def _cache_key(pdf_path: str) -> str:
    try:
        mtime = os.path.getmtime(pdf_path)
    except OSError:
        mtime = 0
    return f"{pdf_path}:{mtime}"


def page_count(pdf_path: str) -> int:
    pdf_path = resolve_on_disk(pdf_path)
    key = _cache_key(pdf_path)
    cached = _count_cache.get(key)
    if cached is not None:
        return cached
    fitz = _fitz()
    if fitz is None:
        return 0
    try:
        with fitz.open(str(pdf_path)) as doc:
            total = int(doc.page_count)
            if len(_count_cache) > 64:
                _count_cache.clear()
            _count_cache[key] = total
            return total
    except Exception:
        return 0


def _save_jpg(pix, dest_path: Path) -> None:
    """JPEG ~10x lighter than PNG for photo-heavy slides: fast decode on the
    weak player CPU, no click lag, tiny tmpfs footprint."""
    dest_path.write_bytes(pix.tobytes("jpg", jpg_quality=85))


def render_page_image(pdf_path: str, page_index: int, dest_path: Path, width_px: Optional[int] = None) -> bool:
    """Render a single page (0-based) to a PNG. Returns False on failure."""
    fitz = _fitz()
    if fitz is None:
        return False
    try:
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with fitz.open(str(pdf_path)) as doc:
            page = doc.load_page(page_index)
            if width_px:
                zoom = width_px / max(1.0, float(page.rect.width))
            else:
                zoom = RENDER_DPI / 72.0
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            pix.save(str(dest_path))
        return True
    except Exception:
        return False


def preview_page(pdf_path: str, page: int, width_px: int = 1400) -> Optional[Path]:
    """Render (and cache) one page for the web preview modal. 1-based page."""
    pdf_path = resolve_on_disk(pdf_path)
    if not is_pdf(pdf_path) or not os.path.exists(str(pdf_path)):
        return None
    total = page_count(pdf_path)
    if total < 1 or page < 1 or page > total:
        return None
    key = hashlib.sha1(_cache_key(pdf_path).encode()).hexdigest()[:16]
    dest = PREVIEW_DIR / key / f"page-{page:04d}.png"
    if dest.exists():
        return dest
    if render_page_image(pdf_path, page - 1, dest, width_px=width_px):
        return dest
    return None


def build_viewer_html(
    pages: List[str],
    mode: str,
    interval: int,
    advance_url: Optional[str] = None,
    retreat_url: Optional[str] = None,
    start_idx: int = 0,
) -> str:
    """Self-contained presenter page. `pages` are image file names relative
    to the viewer HTML (same directory). When `advance_url` is set, reaching
    the end of the deck notifies the playback engine instead of looping;
    `retreat_url` does the same when stepping back from the first page.
    `start_idx` selects the opening page (e.g. the last one when navigating
    backwards across files)."""
    mode = mode if mode in VALID_MODES else "click"
    interval = max(2, int(interval or 15))
    config = {
        "pages": [html.escape(p) for p in pages],
        "mode": mode,
        "interval": interval,
        "advance_url": advance_url or "",
        "retreat_url": retreat_url or "",
        "ping_url": (advance_url or "").replace("/pdf_advance", "/pdf_ping") if advance_url else "",
        "start": max(0, int(start_idx or 0)),
        "end_hint": "Конец документа · ещё один клик — следующий файл",
    }
    cfg = json.dumps(config, ensure_ascii=False)
    return """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>PDF presenter</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  html,body{margin:0;height:100%;background:#000;overflow:hidden}
  #page{position:fixed;inset:0;width:100%;height:100%;object-fit:contain;background:#000}
  #badge{position:fixed;top:14px;right:16px;background:rgba(15,23,42,.62);color:#e2e8f0;
         font:600 22px/1.2 system-ui,sans-serif;padding:6px 12px;border-radius:10px;
         opacity:0;transition:opacity .25s ease;pointer-events:none}
  #badge.show{opacity:1}
  #hint{position:fixed;left:50%;bottom:40px;transform:translateX(-50%);
        background:rgba(15,23,42,.82);color:#f8fafc;font:600 20px/1.3 system-ui,sans-serif;
        padding:10px 18px;border-radius:12px;opacity:0;transition:opacity .2s ease;pointer-events:none}
  #hint.show{opacity:1}
</style>
</head>
<body>
<img id="page" alt="">
<div id="badge"></div>
<div id="hint"></div>
<script>
const CFG = __CFG__;
const img = document.getElementById('page');
const badge = document.getElementById('badge');
const hint = document.getElementById('hint');
let idx = 0, timer = null, badgeT = null, finished = false;
let pendingIdx = 0, endArmedAt = 0;
const IMGS = new Map();

// Load a page into an Image; retry (plain path — query strings break
// file:// lookups) until the background renderer produces the file.
function loadPage(i){
  if (i < 0 || i >= CFG.pages.length) return null;
  let im = IMGS.get(i);
  if (im) return im;
  im = new Image();
  im.dataset.attempts = '0';
  im.onload = () => { renderPending(); };
  im.onerror = () => {
    if (finished) return;
    const n = (parseInt(im.dataset.attempts || '0', 10) || 0) + 1;
    im.dataset.attempts = String(n);
    if (n <= 240) setTimeout(() => { im.src = CFG.pages[i]; }, 1000);
  };
  im.src = CFG.pages[i];
  IMGS.set(i, im);
  return im;
}
function ready(im){ return im && im.complete && im.naturalWidth > 0; }
function commit(i){
  const im = IMGS.get(i);
  if (!ready(im)) return;
  idx = i;
  img.src = im.src;
  endArmedAt = 0;
  hint.classList.remove('show');
  badge.textContent = (idx + 1) + ' / ' + CFG.pages.length;
  badge.classList.add('show');
  clearTimeout(badgeT);
  badgeT = setTimeout(() => badge.classList.remove('show'), 1200);
}
function renderPending(){
  const im = IMGS.get(pendingIdx);
  if (ready(im)) commit(pendingIdx);
}
function preloadAround(i){
  loadPage(i + 1); loadPage(i + 2); loadPage(i - 1);
}
function show(i){
  if (!finished && CFG.advance_url && i >= CFG.pages.length) { maybeAdvance(); return; }
  if (i < 0) i = 0;
  if (!CFG.pages.length) return;
  if (i >= CFG.pages.length) i = i % CFG.pages.length;
  pendingIdx = i;
  // Instant feedback: reflect the requested page right away (with a …
  // marker while its image is still loading), then swap when ready.
  const loaded = ready(IMGS.get(pendingIdx));
  badge.textContent = (pendingIdx + 1) + ' / ' + CFG.pages.length + (loaded ? '' : ' …');
  badge.classList.add('show');
  clearTimeout(badgeT);
  badgeT = setTimeout(() => badge.classList.remove('show'), 1500);
  renderPending();
  loadPage(pendingIdx);
  preloadAround(pendingIdx);
}
function next(){
  if (finished) return;
  // Boundary confirmation: the first click on the last page shows a clear
  // hint, the second click (not a double-fire of the first) advances.
  if (CFG.advance_url && CFG.pages.length > 0 && idx === CFG.pages.length - 1) {
    const now = Date.now();
    if (!endArmedAt) {
      endArmedAt = now;
      hint.textContent = CFG.end_hint || '';
      hint.classList.add('show');
      return;
    }
    if (now - endArmedAt < 400) return;
    finish();
    return;
  }
  show(idx + 1);
}
function retreat(){
  if (finished) return;
  finished = true;
  if (timer) clearInterval(timer);
  if (CFG.retreat_url) fetch(CFG.retreat_url, {cache: 'no-store'}).catch(() => {});
}
function prev(){
  if (finished) return;
  if (CFG.retreat_url && idx === 0) { retreat(); return; }
  show(idx - 1);
}
function finish(){
  if (finished) return;
  finished = true;
  if (timer) clearInterval(timer);
  badge.textContent = (idx + 1) + ' / ' + CFG.pages.length;
  badge.classList.add('show');
  if (CFG.advance_url) fetch(CFG.advance_url, {cache: 'no-store'}).catch(() => {});
}
function maybeAdvance(){ finish(); }
function arm(){
  if (timer) clearInterval(timer);
  timer = null;
  if (CFG.mode === 'auto' && CFG.pages.length > 1) {
    timer = setInterval(() => show(idx + 1), CFG.interval * 1000);
  }
}
const NEXT = ['ArrowRight','ArrowDown','PageDown',' ','Enter'];
const PREV = ['ArrowLeft','ArrowUp','PageUp'];
document.addEventListener('keydown', (e) => {
  if (NEXT.includes(e.key)) { e.preventDefault(); next(); arm(); }
  else if (PREV.includes(e.key)) { e.preventDefault(); prev(); arm(); }
  else if (e.key === 'Home') { e.preventDefault(); show(0); arm(); }
  else if (e.key === 'End') { e.preventDefault(); show(CFG.pages.length - 1); arm(); }
});
document.addEventListener('click', (e) => {
  // right 2/3 -> next, left 1/3 -> prev (also works for touch tap)
  if (e.clientX > window.innerWidth / 3) next(); else prev();
  arm();
});
if (CFG.pages.length) {
  let s = CFG.start || 0;
  if (s < 0 || s >= CFG.pages.length) s = 0;
  loadPage(s); loadPage(s + 1); loadPage(s - 1);
  pendingIdx = s;
  renderPending();
  arm();
}
// Heartbeat: lets the engine detect a frozen/closed viewer and restart it.
if (CFG.ping_url) {
  setInterval(() => { fetch(CFG.ping_url, {cache: 'no-store'}).catch(() => {}); }, 5000);
}
</script>
</body>
</html>
""".replace("__CFG__", cfg)


def _render_pages(pdf_path: str, out: Path, names: List[str]) -> None:
    """Render all missing page images (runs in a background thread).

    Two parallel workers (separate fitz document handles) halve the wait on
    first play. A single broken page must not abort the rest — render the
    remaining ones, then retry the failed pages once."""
    fitz = _fitz()
    if fitz is None:
        return

    def worker(pages: List[int]) -> None:
        failed: List[int] = []
        try:
            with fitz.open(str(pdf_path)) as doc:
                zoom = RENDER_DPI / 72.0
                mat = fitz.Matrix(zoom, zoom)
                for i in pages:
                    dest = out / names[i]
                    if dest.exists():
                        continue
                    try:
                        pix = doc.load_page(i).get_pixmap(matrix=mat, alpha=False)
                        _save_jpg(pix, dest)
                    except Exception:
                        failed.append(i)
                        continue
                    # Yield to the compositor / web UI on the weak player CPU.
                    time.sleep(0.03)
                for i in failed:
                    dest = out / names[i]
                    if dest.exists():
                        continue
                    try:
                        pix = doc.load_page(i).get_pixmap(matrix=mat, alpha=False)
                        _save_jpg(pix, dest)
                    except Exception:
                        pass
        except Exception:
            return

    todo = [i for i in range(len(names)) if not (out / names[i]).exists()]
    if not todo:
        return
    # One worker: two render threads starve the weak player CPU during
    # playback (click lag); JPEG output already renders ~2x lighter.
    worker(todo)


def prepare_viewer(
    pdf_path: str,
    mode: str,
    interval: int,
    work_dir: Path = VIEWER_DIR,
    advance_url: Optional[str] = None,
    retreat_url: Optional[str] = None,
    start_page: Optional[str] = None,
) -> Optional[str]:
    """Build the kiosk viewer for a PDF.

    Opens the document once (page count + first-page render in the same
    session — repeatedly opening a large PDF at playback start stalled the
    weak player CPU). The first page renders synchronously so playback
    starts immediately; the remaining pages render in a background thread.
    Returns a file:// URL for the viewer, or None on failure.
    """
    fitz = _fitz()
    if fitz is None:
        return None
    pdf_path = resolve_on_disk(str(pdf_path))
    try:
        key = hashlib.sha1(_cache_key(pdf_path).encode()).hexdigest()[:16]
        out = Path(work_dir) / key
        out.mkdir(parents=True, exist_ok=True)
        pages_dir = out / "pages"
        pages_dir.mkdir(exist_ok=True)

        with fitz.open(pdf_path) as doc:
            total = int(doc.page_count)
            if total < 1:
                return None
            zoom = RENDER_DPI / 72.0
            mat = fitz.Matrix(zoom, zoom)
            names = [f"pages/page-{i + 1:04d}.jpg" for i in range(total)]

            # Drop stale images when the PDF changed to fewer pages or when
            # the output format changed (png -> jpg).
            live = {n.rsplit("/", 1)[-1] for n in names}
            for stale in pages_dir.glob("*.*"):
                if stale.suffix.lower() in (".png", ".jpg") and stale.name not in live:
                    try:
                        stale.unlink()
                    except OSError:
                        pass

            start_idx = total - 1 if start_page == "last" else 0
            # The opening page must exist before the viewer opens — render
            # it synchronously (this is the frame shown on the first swap).
            try:
                opener = out / names[start_idx]
                if not opener.exists():
                    pix = doc.load_page(start_idx).get_pixmap(matrix=mat, alpha=False)
                    _save_jpg(pix, opener)
            except Exception:
                if start_idx == 0:
                    return None
                start_idx = 0
                opener = out / names[0]
                if not opener.exists():
                    try:
                        pix = doc.load_page(0).get_pixmap(matrix=mat, alpha=False)
                        _save_jpg(pix, opener)
                    except Exception:
                        return None
            viewer = build_viewer_html(
                names, mode, interval,
                advance_url=advance_url, retreat_url=retreat_url, start_idx=start_idx,
            )
            (out / "viewer.html").write_text(viewer, encoding="utf-8")

        if total > 1:
            with _render_lock:
                already = key in _render_in_progress
                if not already:
                    _render_in_progress.add(key)
            if not already:
                threading.Thread(
                    target=_render_pages_guarded, args=(key, pdf_path, out, names), daemon=True
                ).start()
        return f"file://{out}/viewer.html"
    except Exception:
        return None


def warm(pdf_path: str) -> None:
    """Pre-render another deck's pages in the background while the current
    item plays — the transition to it then starts instantly."""
    fitz = _fitz()
    if fitz is None:
        return
    pdf_path = resolve_on_disk(str(pdf_path))
    try:
        key = hashlib.sha1(_cache_key(pdf_path).encode()).hexdigest()[:16]
        out = Path(VIEWER_DIR) / key
        out.mkdir(parents=True, exist_ok=True)
        (out / "pages").mkdir(exist_ok=True)
        with _render_lock:
            if key in _render_in_progress:
                return
            _render_in_progress.add(key)

        def _run() -> None:
            try:
                total = page_count(pdf_path)
                if total < 1:
                    return
                names = [f"pages/page-{i + 1:04d}.jpg" for i in range(total)]
                _render_pages(pdf_path, out, names)
            finally:
                with _render_lock:
                    _render_in_progress.discard(key)

        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def _render_pages_guarded(key: str, pdf_path: str, out: Path, names: List[str]) -> None:
    try:
        _render_pages(pdf_path, out, names)
    finally:
        with _render_lock:
            _render_in_progress.discard(key)


def cleanup(max_age_sec: int = 24 * 3600, work_dir: Path = VIEWER_DIR) -> int:
    """Remove viewer dirs older than max_age_sec. Returns removed count."""
    removed = 0
    base = Path(work_dir)
    if not base.is_dir():
        return 0
    now = time.time()
    for child in base.iterdir():
        try:
            if now - child.stat().st_mtime > max_age_sec:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed
