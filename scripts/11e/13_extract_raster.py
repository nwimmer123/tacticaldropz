"""
11e pipeline -- step 13: extract a layout from a page whose map GW shipped as
ONE flattened raster image instead of vector paths + sprite images.

Why this exists: in the Dec 2026 newMaps.pdf, 26 of the 45 map pages
(exactly the 26 whose layouts were redesigned) are a single CMYK raster
(~31 px per board inch). No text labels, no vector zones/areas, no per-piece
sprites -- so 02_extract_page.py can't read them. The other 19 pages are
still vector and still go through 02/03.

Output is the SAME app JSON schema as 03_flatten_batch.py (zones / areas /
pieces / objectives in landscape board inches, after the same 90 degree
rotation), written to E11_DATA/<dispA>-<dispB>-<layout>.json. Run
06_add_area_rects.py afterwards for cornerPoints, exactly as for vector pages.

What comes from where (all by pixel colour, measured on p10):
  board     -- the near-black frame; assumed 44" x 60" (every dimension label
               checked agrees: zone widths of 22"/30" = exact half-board).
  zones     -- red / blue hue masks. Terrain sitting across a zone edge hides
               the edge, so contour points whose outside neighbourhood is
               terrain (not open board) are dropped and the gap bridged with
               a straight segment (exact for straight edges, a chord for arcs).
  icons     -- Hough circles: radius >= 38px = objective (annulus colour says
               red home / blue home / central); 22-36px = feature badge (teal)
               or eye marker (grey). Expansion objectives are white-bordered
               teal diamonds, found by template match against p10's.
  areas     -- grey low-saturation terrain + everything sitting on it, minus
               icons, holes filled; one connected component per area.
  pieces    -- teal (dense) / gold (light) hue blobs, icons masked out. A
               wall with teal posts and gold rails becomes a dense blob plus
               light blobs -- which is the right answer for LoS anyway.
Area labels come from badge letters (matched against p10's four badges);
an area without its own badge takes the nearest badge's label, the same rule
02_extract_page.py used.

Usage: E11_PDF=... E11_CACHE=... E11_DATA=... E11_PAGES=10-10 python 13_extract_raster.py
       (E11_PAGES may also be a comma list: 10,11,12)
"""
import importlib.util
import json
import math
import os

import cv2
import numpy as np
import pymupdf

HERE = os.path.dirname(os.path.abspath(__file__))
PDF_PATH = os.environ["E11_PDF"]
CACHE = os.environ["E11_CACHE"]
OUT_DIR = os.environ["E11_DATA"]
BOARD_W_IN, BOARD_H_IN = 44.0, 60.0  # portrait, as printed
CANON_PPI = 28.93  # p10's native resolution; all boards are resampled to it
REF_PAGE = 10  # templates (diamond, badge letters) are cut from this page


def DBG(msg):
    if os.environ.get("E11_DEBUG"):
        print(msg)


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), os.path.join(HERE, name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EXTRACT = _load("02_extract_page.py")
FLATTEN = _load("03_flatten_batch.py")


# ---------------------------------------------------------------- raster io
def map_raster(doc, pno):
    page = doc[pno - 1]
    for im in page.get_images(full=True):
        rects = page.get_image_rects(im[0])
        if rects and 300 < rects[0].width < 500:
            pix = pymupdf.Pixmap(doc, im[0])
            if pix.colorspace is None or pix.colorspace.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
            return cv2.cvtColor(a.copy(), cv2.COLOR_RGB2BGR)
    return None


def board_bounds(img):
    """Inner edge of the near-black board frame."""
    dark = img.astype(int).sum(axis=2) < 150
    rows, cols = dark.sum(axis=1), dark.sum(axis=0)
    rr = np.where(rows > 0.5 * rows.max())[0]
    cc = np.where(cols > 0.5 * cols.max())[0]

    def inner(idx, from_low):
        # walk the run of frame lines at one end to its inner edge
        if from_low:
            v = idx[0]
            while v + 1 in set(idx):
                v += 1
            return v + 1
        v = idx[-1]
        while v - 1 in set(idx):
            v -= 1
        return v - 1

    return inner(cc, True), inner(rr, True), inner(cc, False), inner(rr, False)


# ---------------------------------------------------------------- masks
def colour_masks(img):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    H, S, V = hsv[:, :, 0].astype(int), hsv[:, :, 1].astype(int), hsv[:, :, 2].astype(int)
    m = {}
    m["red"] = ((H <= 8) | (H >= 165)) & (S > 110) & (V > 90)
    m["blue"] = (H >= 94) & (H <= 118) & (S > 90) & (V > 60)
    m["teal"] = (H >= 70) & (H < 94) & (S > 90) & (V > 50)
    m["gold"] = (H >= 10) & (H <= 32) & (S > 100) & (V > 110)
    # open board (grid paper) is a warm beige, R-B ~ +10; terrain grey is
    # neutral-to-cool, R-B <= ~0. Brightness alone overlaps completely.
    B, R = img[:, :, 0].astype(int), img[:, :, 2].astype(int)
    warm = R - B
    m["open"] = (warm >= 5) & (S < 45) & (V > 170)
    m["grey"] = (S < 40) & (V > 100) & (V < 245) & (warm < 5)
    return m


def disk(mask_shape, x, y, r):
    m = np.zeros(mask_shape, np.uint8)
    cv2.circle(m, (int(x), int(y)), int(r), 1, -1)
    return m.astype(bool)


# ---------------------------------------------------------------- icons
def find_circles(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    cs = cv2.HoughCircles(cv2.GaussianBlur(g, (5, 5), 1.5), cv2.HOUGH_GRADIENT, dp=1, minDist=30,
                          param1=120, param2=40, minRadius=20, maxRadius=60)
    return [] if cs is None else [tuple(map(float, c)) for c in cs[0]]


def annulus_colour(img, x, y, r):
    m = disk(img.shape[:2], x, y, 0.85 * r) & ~disk(img.shape[:2], x, y, 0.65 * r)
    return img[m].mean(axis=0)  # BGR


def classify_colour(bgr):
    b, g, r = bgr
    if r > 150 and r > g + 60 and r > b + 60:
        return "red"
    if b > g and b > r + 40:
        return "blue"
    if g > r + 30 and g >= b - 10:
        return "teal"
    if abs(r - g) < 25 and abs(g - b) < 25:
        return "grey"
    return "other"


def badge_signature(img, x, y, r):
    """White letter pixels inside the badge, normalised to a 32x32 grid."""
    s = int(r * 0.62)
    crop = img[int(y) - s:int(y) + s, int(x) - s:int(x) + s]
    if crop.size == 0:
        return None
    white = (crop.min(axis=2) > 200).astype(np.float32)
    return cv2.resize(white, (32, 32), interpolation=cv2.INTER_AREA)


_REF = {}


def canonical_board(doc, pno):
    full = map_raster(doc, pno)
    x0, y0, x1, y1 = board_bounds(full)
    img = full[y0:y1 + 1, x0:x1 + 1]
    return cv2.resize(img, (round(BOARD_W_IN * CANON_PPI), round(BOARD_H_IN * CANON_PPI)), interpolation=cv2.INTER_AREA)


def reference(doc):
    """Diamond template + badge letter signatures, cut from REF_PAGE's
    canonical board (positions below were read off it)."""
    if _REF:
        return _REF
    img = canonical_board(doc, REF_PAGE)
    marks = {"diamond": (1000, 334), "AB": (510, 840), "CD": (232, 410), "GH": (904, 246), "EF": (998, 466)}
    _REF["diamond"] = cv2.cvtColor(img[marks["diamond"][1] - 62:marks["diamond"][1] + 62,
                                       marks["diamond"][0] - 62:marks["diamond"][0] + 62], cv2.COLOR_BGR2GRAY)
    _REF["letters"] = {}
    circles = find_circles(img)
    for lab in ("AB", "CD", "GH", "EF"):
        x, y = marks[lab]
        cx, cy, cr = min(circles, key=lambda c: math.hypot(c[0] - x, c[1] - y))
        assert math.hypot(cx - x, cy - y) < 15, f"reference badge {lab} not found"
        _REF["letters"][lab] = badge_signature(img, cx, cy, cr)
    return _REF


def read_badge(img, x, y, r, ref):
    sig = badge_signature(img, x, y, r)
    best, bs = None, -1
    for lab, t in ref["letters"].items():
        score = float((sig * t).sum() / (math.sqrt((sig ** 2).sum() * (t ** 2).sum()) + 1e-6))
        if score > bs:
            best, bs = lab, score
    return best, bs


def find_diamonds(img, ref, thresh=0.55):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    t = ref["diamond"]
    res = cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED)
    out = []
    while True:
        _, mx, _, loc = cv2.minMaxLoc(res)
        if mx < thresh:
            break
        cx, cy = loc[0] + t.shape[1] / 2, loc[1] + t.shape[0] / 2
        out.append((cx, cy, mx))
        cv2.rectangle(res, (loc[0] - 60, loc[1] - 60), (loc[0] + 60, loc[1] + 60), -1, -1)
    return out


# ---------------------------------------------------------------- geometry
def contour_polys(mask, min_px, eps):
    cnts, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    out = []
    for c in cnts:
        if cv2.contourArea(c) < min_px:
            continue
        ap = cv2.approxPolyDP(c, eps, True).reshape(-1, 2)
        if len(ap) >= 3:
            out.append(ap.astype(float))
    return out


def fill_holes(mask):
    # pad with a zero border first: a mask touching the (0,0) corner (a red
    # zone does) would otherwise get flood-filled itself instead of the outside
    m = np.pad(mask.astype(np.uint8), 1)
    h, w = m.shape
    ff = m.copy()
    cv2.floodFill(ff, np.zeros((h + 2, w + 2), np.uint8), (0, 0), 1)
    return (m | (1 - ff)).astype(bool)[1:-1, 1:-1]


def best_seam_line(comp, band, icons, offsets_for):
    """Straight line through `comp` that runs along the most outline-line
    pixels (band). offsets_for(nx, ny) gives the offsets to try for a normal."""
    best = (0, None)
    ts = np.arange(-1500, 1500, 3)
    for deg in range(0, 180, 1):
        t = math.radians(deg)
        nx, ny = -math.sin(t), math.cos(t)  # line normal
        for off in offsets_for(nx, ny):
            px = (nx * off + ts * math.cos(t)).astype(int)
            py = (ny * off + ts * math.sin(t)).astype(int)
            ok = (px >= 0) & (py >= 0) & (px < comp.shape[1]) & (py < comp.shape[0])
            px, py = px[ok], py[ok]
            on = comp[py, px] & ~icons[py, px]
            if on.sum() < 30:
                continue
            score = band[py[on], px[on]].mean()
            if score > best[0]:
                best = (score, (nx, ny, off))
    return best


def cut(comp, line):
    nx, ny, off = line
    yy, xx = np.mgrid[0:comp.shape[0], 0:comp.shape[1]]
    side = (nx * xx + ny * yy) > off
    return [comp & side, comp & ~side]


def split_on_seams(comp, seam, badges, icons):
    """Ruins printed edge to edge merge into one blob; their shared edge is
    a thin dark outline line (slightly ragged, essentially straight, often
    broken and running under an icon). Find the straight line along the
    most outline pixels and cut there, when:
      * the blob holds exactly two badges with the SAME letters (the AB
        triangle pair making a square) -- line must pass between them; or
      * the blob is clearly not one rectangle (a wall base touching a small
        ruin) and the cut leaves every part noticeably more rectangular.
    A single big ruin with two DIFFERENT badges (EF + GH) is one area in the
    vector data and is left alone. (Watershed on the outline mask was tried
    first: the ruins' own texture has dark lines and the flood stopped on
    those.)"""
    s = seam & comp & ~icons
    band = cv2.dilate(s.astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
    inside = [b for b in badges if comp[int(b[2]), int(b[1])]]
    DBG(f"seam split: comp {comp.sum()}px badges {[b[0] for b in inside]}")
    if len(inside) == 2 and inside[0][0] == inside[1][0]:
        (x1, y1), (x2, y2) = (inside[0][1], inside[0][2]), (inside[1][1], inside[1][2])

        def offs(nx, ny):
            d1, d2 = nx * x1 + ny * y1, nx * x2 + ny * y2
            if abs(d1 - d2) < 40:
                return []
            lo, hi = sorted((d1, d2))
            return np.arange(lo + 0.2 * (hi - lo), hi - 0.2 * (hi - lo), 2.0)
        score, line = best_seam_line(comp, band, icons, offs)
        DBG(f"  badge-pair seam line score {score:.2f}")
        if score >= 0.6:
            parts = cut(comp, line)
            if min(p.sum() for p in parts) >= 0.2 * comp.sum():
                return parts
        return [comp]
    if inside or comp.sum() < 2500:
        # a lettered feature ruin is never cut by shape alone (its own
        # outline/shading can look like a seam -- p45's AB trapezoid); the
        # merges this is for are a plain wall base touching a small ruin
        return [comp]
    r0 = rectangularity(comp)
    if r0 > 0.75:
        return [comp]
    ys, xs = np.nonzero(comp)

    def offs(nx, ny):
        proj = nx * xs + ny * ys
        lo, hi = np.percentile(proj, 12), np.percentile(proj, 88)
        return np.arange(lo, hi, 2.0)
    # try the best few lines, not just the single best-scoring one
    score, line = best_seam_line(comp, band, icons, offs)
    DBG(f"  shape seam line score {score:.2f} (rect {r0:.2f})")
    if score < 0.3:
        return [comp]
    parts = cut(comp, line)
    parts = [p for p in parts if p.sum() > 0]
    rs = [rectangularity(p) for p in parts]
    DBG(f"  parts {[int(p.sum()) for p in parts]} rect {[round(r, 2) for r in rs]}")
    if len(parts) == 2 and min(p.sum() for p in parts) >= 0.12 * comp.sum() and all(r > r0 + 0.1 for r in rs):
        out = []
        for p in parts:
            # a cut can leave a part that is itself two pieces (both ends of
            # an L); keep each connected piece
            n, lab = cv2.connectedComponents(p.astype(np.uint8), connectivity=4)
            out += [lab == i for i in range(1, n) if (lab == i).sum() > 300]
        return out
    return [comp]


def rectangularity(mask):
    cnts, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    c = max(cnts, key=cv2.contourArea)
    (_, _), (w, h), _ = cv2.minAreaRect(c)
    return mask.sum() / max(w * h, 1)


def split_on_dimlines(comp, dimlines, min_frac=0.1):
    """A ruin and a wall base whose edges both sit on the same dimension
    line touch through that line. Cut along it only when the blob is clearly
    not one rectangle and every piece it leaves is a good rectangle -- a
    single ruin crossed by a dimension line (still one rectangle) is kept."""
    r0 = rectangularity(comp)
    DBG(f"dim split: comp {comp.sum()}px rect {r0:.2f}")
    if r0 > 0.8:
        return [comp]
    cut = comp & ~dimlines
    n, lab, stats, _ = cv2.connectedComponentsWithStats(cut.astype(np.uint8), connectivity=4)
    big = [i for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= min_frac * comp.sum()]
    if len(big) < 2:
        return [comp]
    parts = [lab == i for i in big]
    DBG(f"  parts rect {[round(rectangularity(p), 2) for p in parts]}")
    if not all(rectangularity(p) > r0 + 0.12 for p in parts):
        return [comp]
    dist = [cv2.distanceTransform((~p).astype(np.uint8), cv2.DIST_L2, 3) for p in parts]
    owner = np.argmin(np.stack(dist), axis=0)
    return [comp & (owner == k) for k in range(len(parts))]


def _line_fit(pts):
    """Direction (unit vector) and a point of a straight run of pixels."""
    p = np.asarray(pts, float)
    vx, vy, x0, y0 = cv2.fitLine(p.astype(np.float32), cv2.DIST_L2, 0, 0.01, 0.01).ravel()
    return np.array([vx, vy]), np.array([x0, y0])


def _intersect(d1, p1, d2, p2):
    A = np.array([d1, -d2]).T
    if abs(np.linalg.det(A)) < 1e-6:
        return None
    t = np.linalg.solve(A, p2 - p1)
    return p1 + t[0] * d1


def zone_polygon(zmask, occluder, openb, eps):
    """Zone outline, with stretches hidden under terrain reconstructed.

    Contour points whose outside neighbourhood is open board (or the board
    edge) are real zone edge; points whose outside is terrain are hidden.
    Each hidden stretch is rebuilt from the visible edges either side of it:
    zone edges are straight lines (plus a few arcs), so if those two edges
    meet at an angle, extend both to their intersection (recovers a step
    corner sitting under a ruin); otherwise bridge straight across."""
    z = cv2.morphologyEx(zmask.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    z = cv2.morphologyEx(z, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8)).astype(bool)
    if z.sum() < 1000:
        return None
    # terrain covering the zone edge can cut a visible bit of zone off from
    # the rest (a ruin tip touching the outer edge): give every occluded
    # pixel to whichever side -- zone or not-zone -- is nearer, which
    # reconnects them; the shape there is then rebuilt below
    occ = cv2.dilate(occluder.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    z_vis = z & ~occ
    # "not zone" must be POSITIVELY seen (open board paper, the other zone);
    # a ruin's light-grey edge fringe is neither and must not vote "out"
    out_vis = openb & ~occ & ~z
    d_in = cv2.distanceTransform((~z_vis).astype(np.uint8), cv2.DIST_L2, 3)
    d_out = cv2.distanceTransform((~out_vis).astype(np.uint8), cv2.DIST_L2, 3)
    # biased toward the zone: this only decides which visible edge runs
    # join up in which order -- every hidden contour point is discarded and
    # rebuilt from the visible edges below, so a bulge here never survives
    # unknown = neither clearly zone nor clearly open. Thin unknown (the
    # white zone outline, grid and dimension lines) is split plainly by
    # nearest side, so it leaves no spikes and never hides an edge. Big
    # unknown (terrain, icons, label text) is biased toward the zone and
    # hides the edge, which is then rebuilt
    unknown = ~z_vis & ~out_vis
    big = cv2.morphologyEx(unknown.astype(np.uint8), cv2.MORPH_OPEN, np.ones((7, 7), np.uint8)).astype(bool) | occ
    thin = unknown & ~big
    m = z_vis | (big & (d_in < d_out + 45)) | (thin & (d_in < d_out))
    m = fill_holes(m).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m)
    keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    m = (lab == keep).astype(np.uint8)
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    c = max(cnts, key=cv2.contourArea).reshape(-1, 2)
    H, W = m.shape
    # a contour point is real, visible zone edge only if clearly-zone and
    # clearly-open pixels both sit right next to it; anything else (terrain,
    # dimension text and lines crossing the edge) is hidden and rebuilt
    unknown_wide = cv2.dilate(big.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
    near_out = cv2.dilate(out_vis.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
    edge = np.zeros(m.shape, bool)
    edge[:3, :] = edge[-3:, :] = True
    edge[:, :3] = edge[:, -3:] = True
    vis = np.array([edge[y, x] or (near_out[y, x] and not unknown_wide[y, x]) for x, y in c])
    # drop tiny visible flecks inside hidden stretches and vice versa
    for _ in range(2):
        v = vis.astype(np.uint8)
        sm = np.convolve(np.concatenate([v[-5:], v, v[:5]]), np.ones(11) / 11, mode="same")[5:-5]
        vis = sm > 0.5
    # a visible run shorter than ~0.7" between hidden stretches is a fleck of
    # terrain edge, not zone edge: hide it so the real edges either side pair up
    n_c = len(vis)
    if vis.any() and not vis.all():
        s0 = int(np.argmax(~vis & np.roll(vis, 1)))
        order = [(s0 + t) % n_c for t in range(n_c)]
        t = 0
        while t < n_c:
            if vis[order[t]]:
                u = t
                while u < n_c and vis[order[u]]:
                    u += 1
                if u - t < 20 and not any(edge[c[order[q]][1], c[order[q]][0]] for q in range(t, u)):
                    for q in range(t, u):
                        vis[order[q]] = False
                t = u
            else:
                t += 1
    if vis.all() or not vis.any():
        pts = c
    else:
        start = int(np.argmax(~vis & np.roll(vis, 1)))  # first hidden point after a visible one
        c = np.roll(c, -start, axis=0)
        vis = np.roll(vis, -start)
        # now c[0] is hidden; walk runs
        runs, i = [], 0
        while i < len(c):
            j = i
            while j < len(c) and vis[j] == vis[i]:
                j += 1
            runs.append((bool(vis[i]), i, j))
            i = j
        out = []
        for idx, (is_vis, i, j) in enumerate(runs):
            if is_vis:
                out.extend(c[i:j].tolist())
                continue
            prev = runs[idx - 1]
            nxt = runs[(idx + 1) % len(runs)]
            A = c[max(prev[1], prev[2] - 25):prev[2]]
            B = c[nxt[1]:min(nxt[2], nxt[1] + 25)]
            DBG(f"  hidden run {i}-{j}: A {len(A)} pts ending {A[-1].tolist() if len(A) else None}, B {len(B)} pts from {B[0].tolist() if len(B) else None}")
            if len(A) >= 8 and len(B) >= 8:
                dA, pA = _line_fit(A)
                dB, pB = _line_fit(B)
                ang = math.degrees(math.acos(min(1, abs(float(dA @ dB)))))
                X = _intersect(dA, pA, dB, pB) if ang > 30 else None
                DBG(f"    angle {ang:.0f} X {None if X is None else X.round().tolist()}")
                if X is not None and 0 <= X[0] < W and 0 <= X[1] < H:
                    xi, yi = int(X[0]), int(X[1])
                    gap = np.linalg.norm(A[-1] - B[0])
                    if occluder[max(0, yi - 3):yi + 4, max(0, xi - 3):xi + 4].any() and \
                            np.linalg.norm(X - A[-1]) < 3 * gap + 60 and np.linalg.norm(X - B[0]) < 3 * gap + 60:
                        out.append([xi, yi])
            # else: straight bridge (implicit: next visible point follows)
        pts = np.array(out)
    ap = cv2.approxPolyDP(np.array(pts, np.int32).reshape(-1, 1, 2), eps, True).reshape(-1, 2)
    return ap.astype(float)


# ---------------------------------------------------------------- main extraction
def extract(doc, pno):
    ref = reference(doc)
    full = map_raster(doc, pno)
    x0, y0, x1, y1 = board_bounds(full)
    img = full[y0:y1 + 1, x0:x1 + 1]
    # GW exported the rasters at different resolutions (29 / 33 / 50 px per
    # inch seen). Every pixel threshold here was tuned at p10's ~29 ppi, so
    # resample each board to exactly that before doing anything else.
    img = cv2.resize(img, (round(BOARD_W_IN * CANON_PPI), round(BOARD_H_IN * CANON_PPI)), interpolation=cv2.INTER_AREA)
    Hpx, Wpx = img.shape[:2]
    sx, sy = BOARD_W_IN / Wpx, BOARD_H_IN / Hpx
    ppi = 1 / ((sx + sy) / 2)
    to_in = lambda x, y: (round(x * sx, 3), round(y * sy, 3))
    masks = colour_masks(img)
    shape = img.shape[:2]

    # ---- icons
    icon_mask = np.zeros(shape, bool)
    eye_mask = np.zeros(shape, bool)  # eyes overhang area edges: never part of an area
    objectives, badges = [], []
    circles = find_circles(img)
    diamonds = find_diamonds(img, ref)
    for (dx, dy, _) in diamonds:
        pts = np.array([(dx, dy - 62), (dx + 62, dy), (dx, dy + 62), (dx - 62, dy)], np.int32)
        dm = np.zeros(shape, np.uint8)
        cv2.fillPoly(dm, [pts], 1)
        icon_mask |= dm.astype(bool)
        objectives.append(("expansion", None, dx, dy))
    for (cx, cy, r) in circles:
        if any(math.hypot(cx - dx, cy - dy) < 60 for dx, dy, _ in diamonds):
            continue  # skull inside a diamond
        col = classify_colour(annulus_colour(img, cx, cy, r))
        if r >= 38:
            kind = {"red": ("home", 1), "blue": ("home", 2), "teal": ("central", None)}.get(col)
            if kind:
                objectives.append((kind[0], kind[1], cx, cy))
                icon_mask |= disk(shape, cx, cy, r + 4)
        elif 22 <= r <= 36:
            if col == "teal":
                lab, score = read_badge(img, cx, cy, r, ref)
                if score < 0.3:
                    continue  # teal round wall piece, not a lettered badge
                badges.append((lab, cx, cy, score, r))
                icon_mask |= disk(shape, cx, cy, r + 3)
            elif col == "grey":
                eye_mask |= disk(shape, cx, cy, r + 3)  # eye marker

    # ---- pieces
    k3 = np.ones((3, 3), np.uint8)
    pieces = []
    piece_mask = np.zeros(shape, bool)
    for kind, key in (("dense", "teal"), ("light", "gold")):
        pm = masks[key] & ~icon_mask & ~eye_mask
        if kind == "dense":
            # badges sit on top of dense wall art: give the badge's disk back
            # to the piece when the ring just outside it is mostly teal
            for (_, bx, by, _, br) in badges:
                ring = disk(shape, bx, by, br + 10) & ~disk(shape, bx, by, br + 4)
                if masks["teal"][ring].mean() > 0.3:
                    pm |= disk(shape, bx, by, br + 4)
        pm = cv2.morphologyEx(pm.astype(np.uint8), cv2.MORPH_OPEN, k3)
        pm = cv2.morphologyEx(pm, cv2.MORPH_CLOSE, k3).astype(bool)
        piece_mask |= pm
        for poly in contour_polys(pm, min_px=0.06 * ppi * ppi, eps=1.2):
            pieces.append((kind, poly))

    # ---- areas
    # icons are left out at first: an objective sitting between two small
    # ruins would otherwise bridge them into one area. Icon pixels are
    # handed to the nearest ruin afterwards.
    am = (masks["grey"] | piece_mask) & ~icon_mask & ~masks["red"] & ~masks["blue"] & ~eye_mask
    # grey also matches grid lines on open board: remove thin structure
    am = cv2.morphologyEx(am.astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    am = cv2.morphologyEx(am, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    # ...but never across open board: two ruins a hair apart stay two ruins
    am = am.astype(bool) & ~masks["open"]
    am = cv2.morphologyEx(am.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    am = fill_holes(am)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(int)
    seam = (hsv[:, :, 1] < 60) & (hsv[:, :, 2] > 35) & (hsv[:, :, 2] < 140)
    # dimension lines are dead straight and axis-aligned and must not cut an
    # area in two (a seam between two ruins never is): strip them out
    darkish = (hsv[:, :, 2] < 160).astype(np.uint8)
    hl = cv2.morphologyEx(darkish, cv2.MORPH_OPEN, np.ones((1, 61), np.uint8))
    vl = cv2.morphologyEx(darkish, cv2.MORPH_OPEN, np.ones((61, 1), np.uint8))
    dimlines = cv2.dilate(hl | vl, np.ones((5, 5), np.uint8)).astype(bool)
    thin_dimlines = cv2.dilate(hl | vl, np.ones((3, 3), np.uint8)).astype(bool)
    seam = cv2.dilate((seam & ~dimlines).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    seam = (seam & ~dimlines) | icon_mask | eye_mask
    n, lab = cv2.connectedComponents(am.astype(np.uint8), connectivity=4)
    _, near_idx = cv2.distanceTransformWithLabels((lab == 0).astype(np.uint8), cv2.DIST_L2, 5,
                                                  labelType=cv2.DIST_LABEL_PIXEL)
    dist = cv2.distanceTransform((lab == 0).astype(np.uint8), cv2.DIST_L2, 5)
    # map each "nearest zero-distance pixel" index back to its component label
    idx_to_lab = np.zeros(near_idx.max() + 1, np.int32)
    ys, xs = np.nonzero(lab > 0)
    zero_pts = np.zeros(lab.shape, bool)
    zero_pts[ys, xs] = True
    flat_idx = near_idx[zero_pts]
    idx_to_lab[flat_idx] = lab[zero_pts]
    give = icon_mask & (lab == 0) & (dist < 45)
    lab[give] = idx_to_lab[near_idx[give]]
    # ...but an icon lying right across ONE ruin cuts it in two the same way.
    # Rejoin pieces meeting under an icon when together they make a better
    # rectangle than either alone (two halves of one ruin), or when one is a
    # scrap; two real ruins meeting under an icon make a worse shape.
    icon_cc_n, icon_cc = cv2.connectedComponents(cv2.dilate(icon_mask.astype(np.uint8), np.ones((9, 9), np.uint8)))
    for k in range(1, icon_cc_n):
        reg = icon_cc == k
        labs, cnts = np.unique(lab[reg & (lab > 0)], return_counts=True)
        labs = [int(l) for l, c in zip(labs, cnts) if c >= 30]
        changed = True
        while changed and len(labs) > 1:
            changed = False
            for i1 in range(len(labs)):
                for i2 in range(i1 + 1, len(labs)):
                    a_, b_ = lab == labs[i1], lab == labs[i2]
                    small = min(a_.sum(), b_.sum()) < 3 * ppi * ppi
                    if small or rectangularity(a_ | b_) > max(rectangularity(a_), rectangularity(b_)) - 0.05:
                        DBG(f"icon rejoin: {a_.sum()} + {b_.sum()} px")
                        lab[b_] = labs[i1]
                        # the icon itself too: its middle can be further
                        # than the 45px hand-out from either half
                        lab[reg & icon_mask & (lab == 0)] = labs[i1]
                        labs.pop(i2)
                        changed = True
                        break
                if changed:
                    break
    # eye markers were kept out of the areas (they often overhang a ruin's
    # edge), but one sitting INSIDE a ruin then bites a chunk out of it (PA
    # mirror C's central ruin). Give back the eye pixels that fall inside
    # the ruin's own convex hull: fills the bite, leaves any overhang out.
    am = lab > 0
    parts = []
    for i in range(1, n):
        comp = fill_holes(lab == i)
        if comp.sum() < 1.0 * ppi * ppi:
            continue
        for part in split_on_seams(comp, seam, badges, icon_mask | eye_mask):
            # a ruin carrying an objective/badge is a feature ruin, never a
            # wall base + ruin pair: don't cut it on a dimension line (p26's
            # diamond ruins have a 12" line straight through them)
            subs = [part] if (icon_mask & part).sum() > 200 else split_on_dimlines(part, thin_dimlines)
            for sub in subs:
                # halves rejoined under an icon can touch only at a corner:
                # close the hairline first so they stay one piece
                sub = cv2.morphologyEx(sub.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)).astype(bool)
                n2, lab2 = cv2.connectedComponents(sub.astype(np.uint8), connectivity=4)
                parts += [lab2 == j for j in range(1, n2) if (lab2 == j).sum() > 50]
    # no real terrain footprint is under ~11 sq in (smallest in the vector
    # pages: 11.4; a bare wall base ~5.5). Anything under 3 is a scrap -- a sliver left by a cut, a
    # rubble fleck: fold it into the area it touches most, else drop it.
    SCRAP = 3 * ppi * ppi  # a lone 5" wall base measures ~5.5 sq in: keep those
    # also anything that is mostly icon: an objective disk handed to a ruin
    # but left detached from it
    def is_scrap(p):
        return p.sum() < SCRAP or (icon_mask | eye_mask)[p].mean() > 0.6
    parts.sort(key=lambda p: (not is_scrap(p), p.sum()))
    while parts and is_scrap(parts[0]):
        p = parts.pop(0)
        ring = cv2.dilate(p.astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool) & ~p
        touch = [(q[ring].sum(), k) for k, q in enumerate(parts)]
        best = max(touch, default=(0, None))
        if best[0] > 5:
            parts[best[1]] = parts[best[1]] | p
            DBG(f"scrap {p.sum()}px folded into neighbour")
        else:
            DBG(f"scrap {p.sum()}px dropped")
        parts.sort(key=lambda q: (not is_scrap(q), q.sum()))
    # Eye markers were kept out of the areas (they often overhang a ruin's
    # edge), but an eye sitting in a ruin then bites a chunk out of it (PA
    # mirror C's central ruin). Fill back the part of the eye inside the
    # ruin's convex hull, only when the eye's centre is inside that hull and
    # no other ruin is nearby. Done on the final, already-split parts: before
    # the splits two corner-touching ruins are still one blob, and a filled
    # eye between them would stop them being separated.
    eye_n, eye_cc = cv2.connectedComponents(eye_mask.astype(np.uint8))
    taken = np.zeros(eye_mask.shape, bool)
    for q in parts:
        taken |= q
    for k in range(1, eye_n):
        reg = eye_cc == k
        band = cv2.dilate(reg.astype(np.uint8), np.ones((25, 25), np.uint8)).astype(bool) & ~reg
        near = [i for i, q in enumerate(parts) if (q & band).any()]
        if len(near) != 1:
            continue
        q = parts[near[0]]
        # must actually touch the ruin, or the fill is a detached blob
        if not (q & cv2.dilate(reg.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)).any():
            continue
        ys, xs = np.nonzero(q)
        hm = np.zeros(q.shape, np.uint8)
        cv2.fillConvexPoly(hm, cv2.convexHull(np.stack([xs, ys], axis=1).astype(np.int32)), 1)
        ey, ex = np.nonzero(reg)
        if not hm[int(ey.mean()), int(ex.mean())]:
            continue
        fill = reg & hm.astype(bool) & ~taken
        # the fill must join the ruin, not sit beside it as a new piece
        nq = cv2.connectedComponents(q.astype(np.uint8), connectivity=4)[0]
        if cv2.connectedComponents((q | fill).astype(np.uint8), connectivity=4)[0] > nq:
            continue
        DBG(f"eye fill: {fill.sum()} px at ({ex.mean():.0f},{ey.mean():.0f})")
        parts[near[0]] = q | fill
    area_polys = []
    for p in parts:
        area_polys += contour_polys(fill_holes(p), min_px=1.0 * ppi * ppi, eps=2.0)

    # ---- zones
    occluder = am | piece_mask | icon_mask
    zones = []
    for player, key in ((1, "red"), (2, "blue")):
        other = masks["blue" if key == "red" else "red"]
        poly = zone_polygon(masks[key], occluder, masks["open"] | other, eps=2.0)
        zones.append({"player": player, "points": [list(to_in(x, y)) for x, y in poly]} if poly is not None else None)

    # ---- labels: badge inside the area, else nearest badge
    def inside(poly, x, y):
        return cv2.pointPolygonTest(poly.astype(np.float32).reshape(-1, 1, 2), (float(x), float(y)), False) >= 0

    features = []
    for i, poly in enumerate(area_polys):
        own = [b for b in badges if inside(poly, b[1], b[2])]
        if own:
            lab = own[0][0]
        elif badges:
            c = poly.mean(axis=0)
            lab = min(badges, key=lambda b: math.hypot(b[1] - c[0], b[2] - c[1]))[0]
        else:
            lab = "?"
        features.append({"id": f"{lab}_{i}", "label": lab, "poly": poly})

    piece_out = []
    for j, (kind, poly) in enumerate(pieces):
        c = poly.mean(axis=0)
        fid = next((f["id"] for f in features if inside(f["poly"], c[0], c[1])), None)
        piece_out.append({"id": f"p{j+1}", "featureId": fid, "terrainType": kind,
                          "points": [to_in(x, y) for x, y in poly]})

    meta = EXTRACT.extract_page_meta(doc[pno - 1])
    layout = {
        "edition": "11e", "sourcePage": pno, "sourceKind": "raster",
        "dispositions": meta["dispositionIds"],
        "missions": [
            {"disposition": meta["dispositionIds"][i], "missionId": meta["missionIds"][i], "missionName": meta["missionNames"][i]}
            for i in (0, 1)
        ],
        "layout": meta["layout"],
        "boardWidth": BOARD_W_IN, "boardHeight": BOARD_H_IN,
        "zones": zones,
        "features": [{"id": f["id"], "label": f["label"], "area": [to_in(x, y) for x, y in f["poly"]]} for f in features],
        "pieces": piece_out,
        "objectives": [{"id": f"obj{i+1}", "type": t, "owner": o, "x": to_in(x, y)[0], "y": to_in(x, y)[1]}
                       for i, (t, o, x, y) in enumerate(objectives)],
        "_debug": {"ppi": round(ppi, 2), "sx_sy": [round(1 / sx, 2), round(1 / sy, 2)],
                   "badges": [(b[0], round(b[3], 2)) for b in badges], "diamonds": [round(d[2], 2) for d in diamonds]},
    }
    return layout, img


def overlay(img, layout, path):
    """Extracted geometry drawn over the PDF board raster, for review."""
    sx = img.shape[1] / layout["boardWidth"]
    sy = img.shape[0] / layout["boardHeight"]
    P = lambda pts: np.array([(x * sx, y * sy) for x, y in pts], np.int32).reshape(-1, 1, 2)
    out = (img * 0.55 + 255 * 0.45).astype(np.uint8)
    rng = np.random.default_rng(3)
    for z in layout["zones"]:
        if z:
            cv2.polylines(out, [P(z["points"])], True, (0, 0, 255) if z["player"] == 1 else (255, 0, 0), 5)
    for f in layout["features"]:
        col = tuple(int(v) for v in rng.integers(40, 220, 3))
        cv2.polylines(out, [P(f["area"])], True, col, 4)
        c = np.array(f["area"]).mean(axis=0)
        cv2.putText(out, f["label"], (int(c[0] * sx) - 15, int(c[1] * sy)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, col, 2)
    for p in layout["pieces"]:
        cv2.polylines(out, [P(p["points"])], True, (0, 120, 0) if p["terrainType"] == "dense" else (0, 160, 230), 2)
    for o in layout["objectives"]:
        col = {"home": (0, 0, 200) if o["owner"] == 1 else (200, 0, 0), "central": (0, 0, 0), "expansion": (200, 0, 200)}[o["type"]]
        cv2.drawMarker(out, (int(o["x"] * sx), int(o["y"] * sy)), col, cv2.MARKER_TILTED_CROSS, 40, 5)
    cv2.imwrite(path, cv2.resize(out, None, fx=0.6, fy=0.6, interpolation=cv2.INTER_AREA))


def flatten(layout):
    """Same rotation/schema as 03_flatten_batch.flatten, but pieces are
    already absolute polygons (no sprite instancing)."""
    W = layout["boardWidth"]
    rot = lambda p: list(FLATTEN.rotate(p, W))
    out = {
        "dispositions": layout["dispositions"], "missions": layout["missions"], "layout": layout["layout"],
        "boardWidth": layout["boardHeight"], "boardHeight": layout["boardWidth"],
        "zones": [], "areas": [], "pieces": [], "objectives": [],
    }
    for z in layout["zones"]:
        if z is None:
            continue
        p1 = z["player"] == 1
        out["zones"].append({
            "player": z["player"],
            "color": "rgba(255,107,107,0.25)" if p1 else "rgba(78,205,196,0.25)",
            "stroke": "rgba(255,107,107,0.6)" if p1 else "rgba(78,205,196,0.6)",
            "points": [rot(p) for p in z["points"]],
        })
    for f in layout["features"]:
        out["areas"].append({"id": f["id"], "label": f["label"], "d": FLATTEN.points_to_d([rot(p) for p in f["area"]])})
    for p in layout["pieces"]:
        out["pieces"].append({"id": p["id"], "featureId": p["featureId"], "terrainType": p["terrainType"],
                              "d": FLATTEN.points_to_d([rot(q) for q in p["points"]])})
    for o in layout["objectives"]:
        x, y = FLATTEN.rotate((o["x"], o["y"]), W)
        out["objectives"].append({"id": o["id"], "type": o["type"], "owner": o["owner"], "x": x, "y": y})
    return out


def parse_pages(s):
    if "," in s:
        return [int(v) for v in s.split(",")]
    a, b = map(int, s.split("-"))
    return list(range(a, b + 1))


if __name__ == "__main__":
    doc = pymupdf.open(PDF_PATH)
    os.makedirs(OUT_DIR, exist_ok=True)
    for pno in parse_pages(os.environ["E11_PAGES"]):
        layout, img = extract(doc, pno)
        with open(os.path.join(CACHE, f"p{pno}-raw.json"), "w") as f:
            json.dump(layout, f, indent=1)
        cv2.imwrite(os.path.join(CACHE, f"p{pno}-board.png"), img)
        overlay(img, layout, os.path.join(CACHE, f"p{pno}-overlay.png"))
        flat = flatten(layout)
        name = f"{flat['dispositions'][0]}-{flat['dispositions'][1]}-{flat['layout']}.json"
        with open(os.path.join(OUT_DIR, name), "w") as f:
            json.dump(flat, f, indent=2)
        cnt = {k: sum(1 for o in flat["objectives"] if o["type"] == k) for k in ("home", "central", "expansion")}
        print(f"p{pno} -> {name}: areas={len(flat['areas'])} pieces={len(flat['pieces'])} "
              f"objectives={cnt} zones={[len(z['points']) for z in flat['zones']]} debug={layout['_debug']}")
