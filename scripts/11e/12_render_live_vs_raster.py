"""
11e pipeline -- step 12: side-by-side of a LIVE data/terrain/11e JSON (drawn
back in the PDF's portrait orientation) against a PDF page's map, for pages
where GW flattened the map into a single raster (Dec 2026 newMaps.pdf: 26 of
the 45 pages). Writes <E11_CACHE>/live_vs_p{N}.png.

Usage: E11_PDF=... E11_CACHE=... E11_PAGES=10-10 python 12_render_live_vs_raster.py
"""
import json
import os
import re

import pymupdf
from PIL import Image, ImageDraw

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PDF_PATH = os.environ["E11_PDF"]
CACHE = os.environ["E11_CACHE"]
LIVE = os.environ.get("E11_LIVE", os.path.join(REPO, "data", "terrain", "11e"))
MANIFEST = os.path.join(REPO, "data", "dispositionMissions.json")
PPI = 14  # px per board inch in the live render


def page_file(doc, pno):
    """Find the live file for a PDF page by its disposition/mission/layout text."""
    t = doc[pno - 1].get_text()
    layout = re.search(r"LAYOUT ([ABC])", t).group(1)
    return layout, t


def live_path_for(pno):
    # page -> file mapping is fixed: pages 9..53 = 15 pairings x A/B/C, in
    # the same order the batch pipeline used. Read it back from the staged
    # cache of the old run if present, else from the order of the manifest.
    with open(MANIFEST) as f:
        m = json.load(f)
    return m


def to_portrait(x, y, H):
    # app (landscape) -> PDF portrait, inverse of 03_flatten_batch's
    # (x, y) -> (y, W_portrait - x). W_portrait = app boardHeight.
    return (H - y, x)


def pts(d):
    n = [float(v) for v in re.findall(r"-?\d+\.?\d*", d)]
    return list(zip(n[0::2], n[1::2]))


def render_live(data):
    W, H = data["boardWidth"], data["boardHeight"]  # landscape
    img = Image.new("RGB", (int(H * PPI) + 1, int(W * PPI) + 1), (235, 235, 228))
    dr = ImageDraw.Draw(img, "RGBA")
    P = lambda x, y: tuple(v * PPI for v in to_portrait(x, y, H))
    for z in data["zones"]:
        col = (200, 30, 30, 140) if z["player"] == 1 else (20, 80, 160, 140)
        dr.polygon([P(*p) for p in z["points"]], fill=col)
    for a in data["areas"]:
        dr.polygon([P(*p) for p in pts(a["d"])], fill=(185, 185, 185, 255), outline=(40, 40, 40))
    for p in data["pieces"]:
        col = (20, 140, 110) if p["terrainType"] == "dense" else (220, 170, 40)
        dr.polygon([P(*q) for q in pts(p["d"])], fill=col)
    for o in data["objectives"]:
        x, y = P(o["x"], o["y"])
        col = {"central": (0, 120, 90), "expansion": (0, 120, 90)}.get(o["type"], (200, 0, 0) if "Red" in o["type"] or o.get("owner") == 1 else (0, 60, 200))
        dr.ellipse([x - 12, y - 12, x + 12, y + 12], fill=col, outline="white", width=3)
    return img


def board_crop(page, dpi=110):
    """Crop to the board's near-black frame: the longest dark row/column runs."""
    import numpy as np
    pix = page.get_pixmap(dpi=dpi)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    a = np.asarray(img).astype(int).sum(axis=2) < 150
    rows = a.sum(axis=1)
    cols = a.sum(axis=0)
    rr = [i for i in range(len(rows)) if rows[i] > 0.5 * rows.max()]
    cc = [i for i in range(len(cols)) if cols[i] > 0.5 * cols.max()]
    return img.crop((min(cc), min(rr), max(cc) + 1, max(rr) + 1))


if __name__ == "__main__":
    import sys
    doc = pymupdf.open(PDF_PATH)
    first, last = map(int, os.environ["E11_PAGES"].split("-"))
    names = sys.argv[1:]  # live file names, in page order
    for i, pno in enumerate(range(first, last + 1)):
        with open(os.path.join(LIVE, names[i])) as f:
            live = render_live(json.load(f))
        page = doc[pno - 1]
        pdf = board_crop(page)
        live = live.resize((int(live.width * pdf.height / live.height), pdf.height))
        out = Image.new("RGB", (pdf.width + live.width + 20, pdf.height), "white")
        out.paste(pdf, (0, 0))
        out.paste(live, (pdf.width + 20, 0))
        out.save(os.path.join(CACHE, os.environ.get("E11_OUTPREFIX", "live_vs_") + f"p{pno}.png"))
        print("wrote", pno, names[i])
