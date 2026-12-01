"""Stamp a guest name onto page 1 of an invite PDF (Gujarati shaped via PyMuPDF insert_htmlbox)."""
import html
import json
import re
from pathlib import Path

import pymupdf

APP = Path(__file__).parent
CONFIG_PATH = APP / "config.json"
OUT = APP / "out"
FONTS = {  # key -> (normal file, bold file)
    "noto": ("NotoSansGujarati.ttf", "NotoSansGujarati-Bold.ttf"),
    "hind": ("HindVadodara-SemiBold.ttf", "HindVadodara-Bold.ttf"),
}
ALIGNS = {"left", "center", "right"}
_archive = pymupdf.Archive(str(APP / "fonts"))


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_defaults(**defaults) -> None:
    cfg = load_config()
    cfg["defaults"].update(defaults)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _css(font: str, bold: bool, align: str, size: float, color: str) -> str:
    file = FONTS[font][1 if bold else 0]   # real bold font file, not a synthetic bold
    return (f"@font-face{{font-family:Guj;src:url({file});}}"
            f"div{{font-family:Guj;font-weight:normal;color:{color};"
            f"font-size:{size}pt;line-height:1;text-align:{align};white-space:nowrap;}}")


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", s).strip("_")[:80] or "guest"


def stamp(template: str, name: str, font: str = "noto", align: str = "center",
          size: float | None = None, dx: float = 0, dy: float = 0, out: Path | None = None,
          bold: bool = False, box=None) -> Path:
    """Write `name` on page 1 of `template`, bottom-aligned on the dotted line. Returns the saved PDF path.
    `box` = the invite's own name box in PDF points [x0,y0,x1,y1]; None = the global config box."""
    cfg = load_config()
    if font not in FONTS:
        raise ValueError(f"unknown font {font}")
    if align not in ALIGNS:
        raise ValueError(f"unknown align {align}")
    name = " ".join(name.split())
    if not name:
        raise ValueError("name is empty")
    size = float(size or cfg["defaults"]["font_size"])
    css = _css(font, bold, align, size, cfg["color"])
    body = f"<div>{html.escape(name)}</div>"
    box = pymupdf.Rect(box or cfg["box"]) + (dx, dy, dx, dy)

    # measure on a scratch page (cheap) so we know how far to push the text down to the line
    scratch = pymupdf.open()
    spare, _ = scratch.new_page(width=600, height=900).insert_htmlbox(box, body, css=css, archive=_archive, scale_low=0)
    scratch.close()
    if spare < 0:
        raise ValueError(f"name does not fit: {name}")

    doc = pymupdf.open(template)
    doc[0].insert_htmlbox(box + (0, spare, 0, spare), body, css=css, archive=_archive, scale_low=0)
    if out is None:
        out = OUT / f"{safe_name(name)}_{Path(template).stem.split('_')[-1]}.pdf"
    out.parent.mkdir(exist_ok=True)
    doc.save(out, garbage=1, deflate=True)
    doc.close()
    return out


def render_page(pdf: Path, index: int, dpi: int, out: Path, clip=None) -> Path:
    with pymupdf.open(pdf) as d:
        d[index].get_pixmap(dpi=dpi, clip=clip).save(out)
    return out


def name_zoom_clip(box=None) -> pymupdf.Rect:
    x0, y0, x1, y1 = box or load_config()["box"]
    return pymupdf.Rect(x0 - 50, y0 - 14, x1 + 20, y1 + 10)
