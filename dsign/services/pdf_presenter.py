"""PDF presenter: renders PDF pages to images and builds a kiosk viewer page.

The viewer is a self-contained HTML file opened by Chrome kiosk (via
WebViewer) — no server routes or auth needed. Two flip modes:

- auto: pages advance every `interval` seconds;
- click: a presenter clicker (USB HID keyboard: PageUp/PageDown/arrows/
  space/enter) or mouse/touch flips pages.
"""

import html
import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

VIEWER_DIR = Path("/run/dsign/pdf-presenter")
RENDER_DPI = 110
VALID_MODES = ("auto", "click")


def is_pdf(path: str) -> bool:
    return str(path or "").lower().rsplit(".", 1)[-1] == "pdf"


def _fitz():
    try:
        import fitz  # PyMuPDF
        return fitz
    except Exception:
        return None


def page_count(pdf_path: str) -> int:
    fitz = _fitz()
    if fitz is None:
        return 0
    try:
        with fitz.open(str(pdf_path)) as doc:
            return int(doc.page_count)
    except Exception:
        return 0


def build_viewer_html(pages: List[str], mode: str, interval: int) -> str:
    """Self-contained presenter page. `pages` are image file names relative
    to the viewer HTML (same directory)."""
    mode = mode if mode in VALID_MODES else "click"
    interval = max(2, int(interval or 15))
    config = {
        "pages": [html.escape(p) for p in pages],
        "mode": mode,
        "interval": interval,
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
let idx = 0, timer = null, badgeT = null;
function show(i){
  idx = (i + CFG.pages.length) % CFG.pages.length;
  img.src = CFG.pages[idx];
  badge.textContent = (idx + 1) + ' / ' + CFG.pages.length;
  badge.classList.add('show');
  clearTimeout(badgeT);
  badgeT = setTimeout(() => badge.classList.remove('show'), 1200);
}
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
  if (NEXT.includes(e.key)) { e.preventDefault(); show(idx + 1); arm(); }
  else if (PREV.includes(e.key)) { e.preventDefault(); show(idx - 1); arm(); }
  else if (e.key === 'Home') { e.preventDefault(); show(0); arm(); }
  else if (e.key === 'End') { e.preventDefault(); show(CFG.pages.length - 1); arm(); }
});
document.addEventListener('click', (e) => {
  // right 2/3 -> next, left 1/3 -> prev (also works for touch tap)
  show(idx + (e.clientX > window.innerWidth / 3 ? 1 : -1)); arm();
});
if (CFG.pages.length) { show(0); arm(); }
</script>
</body>
</html>
""".replace("__CFG__", cfg)


def prepare_viewer(pdf_path: str, mode: str, interval: int, work_dir: Path = VIEWER_DIR) -> Optional[str]:
    """Render the PDF into `work_dir/<hash>/` and write viewer.html there.

    Returns a file:// URL for the viewer, or None when rendering is
    impossible (missing PyMuPDF / unreadable file).
    """
    fitz = _fitz()
    if fitz is None:
        return None
    pdf_path = str(pdf_path)
    try:
        key = hashlib.sha1(f"{pdf_path}:{os.path.getmtime(pdf_path)}".encode()).hexdigest()[:16]
        out = Path(work_dir) / key
        out.mkdir(parents=True, exist_ok=True)
        pages_dir = out / "pages"
        pages_dir.mkdir(exist_ok=True)

        with fitz.open(pdf_path) as doc:
            total = int(doc.page_count)
            if total < 1:
                return None
            names: List[str] = []
            zoom = RENDER_DPI / 72.0
            mat = fitz.Matrix(zoom, zoom)
            for i in range(total):
                name = f"pages/page-{i + 1:04d}.png"
                dest = out / name
                if not dest.exists():
                    pix = doc.load_page(i).get_pixmap(matrix=mat, alpha=False)
                    pix.save(str(dest))
                names.append(name)

        # Drop stale page images when the PDF changed to fewer pages.
        for stale in pages_dir.glob("*.png"):
            if stale.name not in {n.rsplit("/", 1)[-1] for n in names}:
                try:
                    stale.unlink()
                except OSError:
                    pass

        viewer = build_viewer_html(names, mode, interval)
        (out / "viewer.html").write_text(viewer, encoding="utf-8")
        return f"file://{out}/viewer.html"
    except Exception:
        return None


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
