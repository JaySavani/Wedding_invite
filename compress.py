"""Shrink an invite PDF: CMYK print JPEGs -> RGB JPEG (quality 85), same resolution.

Uses the embedded ICC profile for accurate CMYK -> RGB colours. (`doc.rewrite_images` garbles these CMYK
images, so every JPEG is re-encoded by hand with page.replace_image.)
"""
from pathlib import Path

import pymupdf

QUALITY = 85


def compress(src: str | Path, dst: str | Path, progress_cb=None, quality: int = QUALITY) -> Path:
    """Write a compressed copy of `src` to `dst`. progress_cb(fraction 0..1) is called as images are done."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    pymupdf.TOOLS.set_icc(True)
    doc = pymupdf.open(src)
    try:
        jobs = []          # (page index, xref, smask), each JPEG once
        seen = set()
        for pno, page in enumerate(doc):
            for img in page.get_images(full=True):
                xref, smask = img[0], img[1]
                if xref in seen or doc.xref_get_key(xref, "Filter")[1] != "[/DCTDecode]":
                    continue
                seen.add(xref)
                jobs.append((pno, xref, smask))
        for i, (pno, xref, smask) in enumerate(jobs):
            if smask:   # all masks in these invites are fully opaque; refuse to drop a real one
                m = pymupdf.Pixmap(doc, smask)
                if min(m.samples) != 255:
                    raise ValueError(f"image {xref} has real transparency; not compressing")
            pix = pymupdf.Pixmap(doc, xref)
            if pix.colorspace is None or pix.colorspace.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            doc[pno].replace_image(xref, stream=pix.tobytes("jpeg", jpg_quality=quality))
            if progress_cb:
                progress_cb(0.9 * (i + 1) / len(jobs))
        tmp = dst.with_name(dst.name + ".tmp")
        doc.save(tmp, garbage=4, deflate=True)
    finally:
        doc.close()
    tmp.replace(dst)
    if progress_cb:
        progress_cb(1.0)
    return dst


if __name__ == "__main__":
    import sys
    a, b = sys.argv[1:3]
    out = compress(a, b, lambda p: print(f"\r{p:.0%}", end=""))
    print(f"\n{Path(a).stat().st_size/1e6:.1f} MB -> {out.stat().st_size/1e6:.1f} MB")
