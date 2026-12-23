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


def new_advance(token: str) -> threading.Event:
    """Arm a one-shot 'deck finished' signal for the currently playing PDF."""
    global _advance_token
    _advance_token = str(token or "")
    _advance_event.clear()
    return _advance_event


def trigger_advance(token: str) -> bool:
    """Called by the kiosk viewer (via the local API) when the deck ends."""
    if _advance_token and token == _advance_token:
        _advance_event.set()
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


def build_viewer_html(pages: List[str], mode: str, interval: int, advance_url: Optional[str] = None) -> str:
    """Self-contained presenter page. `pages` are image file names relative
    to the viewer HTML (same directory). When `advance_url` is set, reaching
    the end of the deck (click-next on the last page, or auto wrap) notifies
    the playback engine instead of looping the document."""
    mode = mode if mode in VALID_MODES else "click"
    interval = max(2, int(interval or 15))
    config = {
        "pages": [html.escape(p) for p in pages],
        "mode": mode,
        "interval": interval,
        "advance_url": advance_url or "",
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
</style>
</head>
<body>
<img id="page" alt="">
<div id="badge"></div>
<script>
const CFG = __CFG__;
const img = document.getElementById('page');
const badge = document.getElementById('badge');
let idx = 0, timer = null, badgeT = null, finished = false;
let pendingIdx = 0, lastPageSince = 0;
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
  badge.textContent = (idx + 1) + ' / ' + CFG.pages.length;
  badge.classList.add('show');
  clearTimeout(badgeT);
  badgeT = setTimeout(() => badge.classList.remove('show'), 1200);
  if (idx === CFG.pages.length - 1) lastPageSince = Date.now();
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
  // If the page is already loaded swap instantly; otherwise keep the
  // current slide on screen (no black flash) until it arrives.
  renderPending();
  loadPage(pendingIdx);
  preloadAround(pendingIdx);
}
function next(){
  if (finished) return;
  // Guard against click-spam: advancing past the deck requires the last
  // page to be on screen for a few seconds.
  if (CFG.advance_url && idx === CFG.pages.length - 1) {
    if (Date.now() - lastPageSince < 3000) return;
    finish(); return;
  }
  show(idx + 1);
}
function prev(){ if (!finished) show(idx - 1); }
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
  loadPage(0); loadPage(1);
  pendingIdx = 0;
  renderPending();
  arm();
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
) -> Optional[str]:
    """Build the kiosk viewer for a PDF.

    Renders the first page synchronously (playback starts immediately) and
    the remaining pages in a background thread — rendering a large deck
    inline used to hang the whole appliance on first play.
    Returns a file:// URL for the viewer, or None on failure.
    """
    fitz = _fitz()
    if fitz is None:
        return None
    pdf_path = str(pdf_path)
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
        names = [f"pages/page-{i + 1:04d}.jpg" for i in range(total)]

        # Drop stale images when the PDF changed to fewer pages or when the
        # output format changed (png -> jpg).
        live = {n.rsplit("/", 1)[-1] for n in names}
        for stale in pages_dir.glob("*.*"):
            if stale.suffix.lower() in (".png", ".jpg") and stale.name not in live:
                try:
                    stale.unlink()
                except OSError:
                    pass

        # Page 1 must exist before the viewer opens.
        if not (out / names[0]).exists():
            fitz = _fitz()
            try:
                with fitz.open(pdf_path) as doc:
                    zoom = RENDER_DPI / 72.0
                    pix = doc.load_page(0).get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                    _save_jpg(pix, out / names[0])
            except Exception:
                return None

        viewer = build_viewer_html(names, mode, interval, advance_url=advance_url)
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
