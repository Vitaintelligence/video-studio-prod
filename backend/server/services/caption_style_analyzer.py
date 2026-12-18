"""Free, local caption-style extraction from a screenshot (Pillow + numpy; optional `tesseract` binary).

No network, no paid service, no model download. The image is decoded and analysed in memory only: it is never
written to disk or storage and never logged (neither are OCR results).

Pipeline (on a downscaled copy):
  1. caption band   - the horizontal band with the densest strong luminance edges (text strokes).
  2. background     - dominant colour on the band's border ring; a uniform block that ends before the
                      surrounding image does is reported as a box (box_color / box_opacity).
  3. glyph colours  - foreground pixels are clustered; the cluster that hugs the background and wraps the fill
                      is the outline (thickness -> outline_width); the largest fill is text_color; a distinct,
                      saturated, horizontally localised fill is highlight_color.
  4. geometry       - text height -> size, band centre -> position, stroke/height -> weight, word gaps -> max_words,
                      glyph-top uniformity -> uppercase (or OCR when tesseract is on PATH).
"""

from __future__ import annotations

import colorsys
import shutil
import subprocess
from dataclasses import dataclass
from io import BytesIO

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from server.runtime.caption_ass import FONT_SIZE_1080, REFERENCE_WIDTH
from server.schemas.caption import CaptionStyle
from server.services.caption_styles import list_presets

ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}
MAX_SOURCE_PIXELS = 40_000_000  # decompression-bomb guard (a 8 MB file can still declare a huge canvas)
MIN_SIDE = 64
WORK_SHORT_SIDE = 540  # analysis resolution: half of a 1080 px short side
EDGE_THRESHOLD = 48.0  # luminance step that counts as a strong edge
FG_DISTANCE = 60.0  # RGB distance from the background that counts as "ink"
CLUSTER_MERGE = 48.0
MIN_CLUSTER_SHARE = 0.05
OCR_TIMEOUT_SECONDS = 8
ADJ_RADIUS = 3  # analysis px: a fill wrapped by an outline at least ~2 px thick never comes this close to background


class CaptionImageError(ValueError):
    """The upload is not a usable png/jpeg/webp image. Message is client-safe."""


@dataclass
class _Cluster:
    color: np.ndarray  # mean RGB
    mask: np.ndarray  # bool, region-sized
    count: int
    bg_adj: float = 0.0
    coverage: float = 0.0
    edge_prox: float = 0.0


# --------------------------------------------------------------------------- helpers
def _hex(rgb) -> str:
    r, g, b = (int(round(float(c))) for c in rgb)
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def _dist(a: np.ndarray, b) -> np.ndarray:
    return np.sqrt(((a.astype(np.float32) - np.asarray(b, dtype=np.float32)) ** 2).sum(axis=-1))


def _saturation_value(rgb) -> tuple[float, float]:
    _, s, v = colorsys.rgb_to_hsv(*(float(c) / 255.0 for c in rgb))
    return s, v


def _dilate(mask: np.ndarray, r: int = 1) -> np.ndarray:
    out = mask.copy()
    p = np.pad(mask, r)
    h, w = mask.shape
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            out |= p[r + dy:r + dy + h, r + dx:r + dx + w]
    return out


def _runs(flags: np.ndarray) -> list[tuple[int, int]]:
    """[start, end) index pairs of consecutive True values."""
    runs, start = [], None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    k = max(1, int(k))
    return np.convolve(x, np.ones(k) / k, mode="same") if k > 1 else x


def _hedges(rgb: np.ndarray) -> np.ndarray:
    """Strong horizontal colour steps (max over channels, so an equal-luminance red-on-grey word still counts)."""
    return np.abs(np.diff(rgb.astype(np.int16), axis=1)).max(axis=-1) > EDGE_THRESHOLD


# --------------------------------------------------------------------------- decode
def load_image(data: bytes) -> np.ndarray:
    """Decode (in memory) and downscale to the analysis resolution. Raises CaptionImageError."""
    try:
        img = Image.open(BytesIO(data))
        fmt = (img.format or "").upper()
        if fmt not in ALLOWED_FORMATS:
            raise CaptionImageError("Image must be PNG, JPEG or WebP.")
        w, h = img.size
        if w * h > MAX_SOURCE_PIXELS:
            raise CaptionImageError("Image dimensions are too large.")
        if min(w, h) < MIN_SIDE:
            raise CaptionImageError("Image is too small to analyse.")
        if fmt == "JPEG":
            img.draft("RGB", (max(1, w // 2), max(1, h // 2)))
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            base = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
            img = Image.alpha_composite(base, rgba)
        img = img.convert("RGB")
    except CaptionImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise CaptionImageError("Image could not be read.") from exc
    w, h = img.size
    short = min(w, h)
    if short > WORK_SHORT_SIDE:
        f = WORK_SHORT_SIDE / short
        img = img.resize((max(1, round(w * f)), max(1, round(h * f))), Image.Resampling.BOX)
    return np.asarray(img, dtype=np.uint8)


# --------------------------------------------------------------------------- band
def find_caption_band(rgb: np.ndarray) -> dict | None:
    """Rows/cols of the densest strong-edge band, plus how dominant it is. None when there is no text-like edge."""
    h, w = rgb.shape[:2]
    gx = _hedges(rgb)  # vertical stroke edges: dense inside text, sparse in photos
    row = gx.sum(axis=1) / max(w, 1)
    sm = _smooth(row, max(3, h // 120))
    peak = float(sm.max()) if sm.size else 0.0
    if peak < 0.01:
        return None
    pk = int(sm.argmax())
    runs = _runs(sm >= peak * 0.25)
    i = next(k for k, r in enumerate(runs) if r[0] <= pk < r[1])
    lo = hi = i
    y0, y1 = runs[i]
    # Merge neighbouring strong runs across short dips so a two- or three-line caption stays one block.
    gap_allow = max(3, y1 - y0)
    while hi + 1 < len(runs) and runs[hi + 1][0] - y1 <= gap_allow \
            and sm[runs[hi + 1][0]:runs[hi + 1][1]].max() >= peak * 0.35 and runs[hi + 1][1] - y0 <= 4 * gap_allow:
        hi += 1
        y1 = runs[hi][1]
    while lo > 0 and y0 - runs[lo - 1][1] <= gap_allow \
            and sm[runs[lo - 1][0]:runs[lo - 1][1]].max() >= peak * 0.35 and y1 - runs[lo - 1][0] <= 4 * gap_allow:
        lo -= 1
        y0 = runs[lo][0]
    col = gx[y0:y1].sum(axis=0).astype(np.float32)
    colsm = _smooth(col, max(3, w // 60))
    if colsm.max() <= 0:
        return None
    on = np.flatnonzero(colsm >= colsm.max() * 0.08)
    x0, x1 = int(on.min()), int(on.max()) + 2
    strength = peak / (float(sm.mean()) + 1e-6)
    return {"y0": y0, "y1": y1, "x0": max(0, x0), "x1": min(w, x1), "strength": strength}


# --------------------------------------------------------------------------- colours
def _ring(region: np.ndarray, t: int = 2) -> np.ndarray:
    top, bottom = region[:t].reshape(-1, 3), region[-t:].reshape(-1, 3)
    left, right = region[t:-t, :t].reshape(-1, 3), region[t:-t, -t:].reshape(-1, 3)
    return np.concatenate([top, bottom, left, right])


def _dominant(pixels: np.ndarray) -> tuple[np.ndarray, float]:
    """Dominant colour (mean of the most common 32-level bucket) and the share of pixels near it."""
    q = (pixels // 32).astype(np.int32)
    key = q[:, 0] * 64 + q[:, 1] * 8 + q[:, 2]
    top = int(np.bincount(key, minlength=512).argmax())
    color = pixels[key == top].astype(np.float32).mean(axis=0)
    share = float((_dist(pixels, color) < 36).mean())
    return color, share


def _is_blend(color: np.ndarray, a: np.ndarray, b: np.ndarray, tol: float = 28.0) -> bool:
    """True when `color` sits on the line between `a` and `b` (an anti-aliasing edge, not a real colour)."""
    ab = b - a
    n = float(ab @ ab)
    if n < 1e-6:
        return False
    t = float((color - a) @ ab) / n
    return 0.12 < t < 0.88 and float(np.linalg.norm(a + t * ab - color)) < tol


def _clusters(region: np.ndarray, fg: np.ndarray, bg: np.ndarray) -> list[_Cluster]:
    pix = region[fg]
    if pix.size == 0:
        return []
    q = (pix // 32).astype(np.int32)
    key = q[:, 0] * 64 + q[:, 1] * 8 + q[:, 2]
    counts = np.bincount(key, minlength=512)
    order = [int(k) for k in np.argsort(-counts) if counts[k] > 0]
    centers: list[np.ndarray] = []
    weights: list[int] = []
    bucket_to_cluster: dict[int, int] = {}
    for k in order:
        mean = pix[key == k].astype(np.float32).mean(axis=0)
        for i, c in enumerate(centers):
            if np.linalg.norm(c - mean) < CLUSTER_MERGE:
                n = int(counts[k])
                centers[i] = (c * weights[i] + mean * n) / (weights[i] + n)
                weights[i] += n
                bucket_to_cluster[k] = i
                break
        else:
            centers.append(mean)
            weights.append(int(counts[k]))
            bucket_to_cluster[k] = len(centers) - 1
    total = float(len(pix))
    kept: list[int] = []
    for i in sorted(range(len(centers)), key=lambda i: -weights[i]):
        if weights[i] / total < MIN_CLUSTER_SHARE:
            continue
        anchors = [np.asarray(bg, dtype=np.float32)] + [centers[j] for j in kept]
        if any(_is_blend(centers[i], a, b) for ai, a in enumerate(anchors) for b in anchors[ai + 1:]):
            continue  # the soft edge between two real colours (e.g. fill->outline), not a colour of its own
        kept.append(i)
    if not kept:
        return []
    # Every foreground pixel goes to its nearest kept centre (anti-aliasing included), unless it is far from all.
    d = np.stack([_dist(region, centers[i]) for i in kept], axis=-1)
    nearest = d.argmin(axis=-1)
    near_ok = d.min(axis=-1) < FG_DISTANCE * 1.2
    out = []
    for j, i in enumerate(kept):
        m = fg & near_ok & (nearest == j)
        if m.any():
            out.append(_Cluster(color=region[m].astype(np.float32).mean(axis=0), mask=m, count=int(m.sum())))
    return sorted(out, key=lambda c: -c.count)


def _stem_width(line_ink: np.ndarray) -> float:
    """Median horizontal run length of ink across the line: dominated by vertical stems, i.e. the stroke width."""
    runs: list[int] = []
    for row in line_ink:
        padded = np.concatenate([[False], row, [False]])
        d = np.diff(padded.astype(np.int8))
        starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
        runs.extend((ends - starts).tolist())
    return float(np.median(runs)) if runs else 1.0


# --------------------------------------------------------------------------- OCR (optional)
def _tesseract() -> str | None:
    return shutil.which("tesseract")


def _ocr_lines(ink: np.ndarray) -> list[str] | None:
    """Text lines from a binary ink mask via the `tesseract` CLI (stdin -> stdout). None when unavailable."""
    exe = _tesseract()
    if not exe or not ink.any():
        return None
    img = Image.fromarray(np.where(ink, 0, 255).astype(np.uint8), "L")
    img = ImageOps.expand(img.resize((img.width * 2, img.height * 2), Image.Resampling.NEAREST), border=20, fill=255)
    buf = BytesIO()
    img.save(buf, "PNG")
    try:
        proc = subprocess.run([exe, "stdin", "stdout", "--psm", "6"], input=buf.getvalue(), capture_output=True,
                              timeout=OCR_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [" ".join(ln.split()) for ln in proc.stdout.decode("utf-8", "replace").splitlines()]
    return [ln for ln in lines if ln]


# --------------------------------------------------------------------------- main entry
def _nearest_preset(features: dict) -> dict:
    def score(style: dict) -> float:
        s = 0.0
        s += 2.0 * ((style["box_color"] is not None) == features["box"])
        s += 2.0 * ((style["highlight_color"] is not None) == features["highlight"])
        s += 1.0 * ((style["outline_color"] is not None) == features["outline"])
        s += 1.0 * (style["uppercase"] == features["uppercase"])
        s += 0.5 * (style["position"] == features["position"])
        s += 0.5 * (style["weight"] == features["weight"])
        return s

    return max(list_presets(), key=lambda p: score(p["style"]))


def analyze_caption_image(data: bytes) -> dict:
    """-> {"style": CaptionStyle, "confidence": float, "method": "local", "notes": [str]}.
    Raises CaptionImageError for unreadable / unsupported images."""
    rgb = load_image(data)
    H, W = rgb.shape[:2]
    to_ref = REFERENCE_WIDTH / float(min(W, H))  # analysis px -> px on a 1080 px short side
    notes: list[str] = []

    band = find_caption_band(rgb)
    if band is None:
        fallback = list_presets()[0]
        style = CaptionStyle.model_validate({**fallback["style"], "preset": "custom"})
        return {"style": style, "confidence": 0.05, "method": "local",
                "notes": ["No caption text was found; using the default look."]}

    y0, y1, x0, x1 = band["y0"], band["y1"], band["x0"], band["x1"]
    band_h = max(1, y1 - y0)

    # ---- background + box: dominant colour on a tight ring around the edge band
    pad = max(2, round(band_h * 0.15))
    sy0, sy1, sx0, sx1 = max(0, y0 - pad), min(H, y1 + pad), max(0, x0 - pad), min(W, x1 + pad)
    bg, ring_share = _dominant(_ring(rgb[sy0:sy1, sx0:sx1]))
    box_color, box_opacity, is_box = None, 0.0, False
    bx0, bx1, by0, by1 = 0, W, 0, H
    if ring_share >= 0.6:
        tol = 30.0
        match = _dist(rgb, bg) < tol
        bx0, bx1 = sx0, sx1
        rows = match[y0:y1]
        while bx0 > 0 and rows[:, bx0 - 1].mean() > 0.85:
            bx0 -= 1
        while bx1 < W and rows[:, bx1].mean() > 0.85:
            bx1 += 1
        cols = match[:, x0:x1]
        by0, by1 = sy0, sy1
        while by0 > 0 and cols[by0 - 1].mean() > 0.85:
            by0 -= 1
        while by1 < H and cols[by1].mean() > 0.85:
            by1 += 1
        margin = 2
        bounded_x = bx0 > margin and bx1 < W - margin
        bounded_y = by0 > margin and by1 < H - margin
        if bounded_x and bounded_y:
            outside = np.concatenate([
                rgb[max(0, by0 - 4):by0, bx0:bx1].reshape(-1, 3), rgb[by1:by1 + 4, bx0:bx1].reshape(-1, 3),
                rgb[by0:by1, max(0, bx0 - 4):bx0].reshape(-1, 3), rgb[by0:by1, bx1:bx1 + 4].reshape(-1, 3),
            ])
            if outside.size and float(_dist(outside, bg).mean()) > 40:
                is_box = True
                inside = rgb[by0:by1, bx0:bx1][match[by0:by1, bx0:bx1]]
                std_in = float(inside.astype(np.float32).std(axis=0).mean()) if inside.size else 0.0
                wide = rgb[max(0, by0 - band_h * 2):by0].reshape(-1, 3)
                std_out = float(wide.astype(np.float32).std(axis=0).mean()) if wide.size else 0.0
                box_opacity = 1.0 if (std_out < 8 or std_in < 3) else float(np.clip(1.0 - std_in / std_out, 0.3, 1.0))
                box_opacity = round(box_opacity * 20) / 20
                true_box = bg
                if box_opacity < 1.0 and wide.size:
                    # observed = a * box + (1 - a) * scene  ->  un-mix with the average scene colour around it
                    scene_mean = wide.astype(np.float32).mean(axis=0)
                    true_box = np.clip((bg - (1.0 - box_opacity) * scene_mean) / box_opacity, 0, 255)
                box_color = _hex(true_box)
        if not is_box:
            bx0, bx1, by0, by1 = 0, W, 0, H
    if is_box:
        notes.append("A solid box sits behind the text.")
    if ring_share < 0.6:
        notes.append("The background behind the text is busy, so colours are less certain.")

    # ---- glyph colours, in a roomier region (the edge band under-covers ascenders/descenders), kept inside a box
    pad = max(4, round(band_h * 0.6))
    ry0, ry1 = max(by0, y0 - pad), min(by1, y1 + pad)
    rx0, rx1 = max(bx0, x0 - pad), min(bx1, x1 + pad)
    region = rgb[ry0:ry1, rx0:rx1]
    fg = _dist(region, bg) > FG_DISTANCE
    clusters = _clusters(region, fg, bg)
    if not clusters:
        fallback = list_presets()[0]
        style = CaptionStyle.model_validate({**fallback["style"], "preset": "custom"})
        return {"style": style, "confidence": 0.1, "method": "local",
                "notes": ["Caption text could not be separated from the background; using the default look."]}
    # "Surely background": near the background colour AND so are all 8 neighbours. This keeps the 1 px
    # anti-aliased seam between a fill and its outline (which can sit close to a grey background) out of it.
    bg_sure = ~_dilate(fg, 1)
    bg_near = _dilate(bg_sure, ADJ_RADIUS)
    strong = np.zeros(fg.shape, dtype=bool)
    strong[:, 1:] |= _hedges(region)
    strong[1:, :] |= _hedges(region.transpose(1, 0, 2)).T
    edge_near = _dilate(strong, 2)
    tx0, tx1 = max(0, x0 - rx0), min(region.shape[1], x1 - rx0)
    span_cols = max(1, tx1 - tx0)
    for c in clusters:
        c.bg_adj = float(bg_near[c.mask].mean())
        c.coverage = float(c.mask[:, tx0:tx1].any(axis=0).sum() / span_cols)
        c.edge_prox = float(edge_near[c.mask].mean())
    # Big flat blobs (a face, a sleeve) are not glyph strokes: strokes always sit next to strong edges.
    clusters = [c for c in clusters if c.edge_prox >= 0.5] or clusters

    outline: _Cluster | None = None
    cand = max(clusters, key=lambda c: c.bg_adj)
    others = [c for c in clusters if c is not cand]
    if others and cand.bg_adj >= 0.3 and cand.coverage >= 0.5:
        near_cand = _dilate(cand.mask, 2)
        for f in others:
            f_edge = f.mask & _dilate(~f.mask, 1)
            wraps = float(near_cand[f_edge].mean()) if f_edge.any() else 0.0
            if f.bg_adj <= min(0.2, cand.bg_adj - 0.2) and wraps >= 0.5:
                outline = cand
                break
    fills = [c for c in clusters if c is not outline]
    text = max(fills, key=lambda c: c.count * c.edge_prox)
    highlight = None
    fill_total = float(sum(c.count for c in fills))
    for c in fills:
        if c is text:
            continue
        s, v = _saturation_value(c.color)
        if (s >= 0.45 and v >= 0.4 and float(np.linalg.norm(c.color - text.color)) >= 90
                and c.count / fill_total >= 0.04 and c.coverage <= 0.75 * max(text.coverage, 1e-6)):
            if highlight is None or c.count > highlight.count:
                highlight = c
    if highlight is not None:
        notes.append("One word is filled in a different colour; it is used as the spoken-word highlight.")

    ink = text.mask | (highlight.mask if highlight is not None else False)
    edge = ink & _dilate(~ink, 1)
    perimeter = max(int(edge.sum()), 1)
    outline_color, outline_width = None, 0.0
    if outline is not None:
        outline_color = _hex(outline.color)
        outline_width = float(np.clip(outline.count / perimeter * to_ref, 0.5, 8.0))
        outline_width = round(outline_width * 2) / 2

    # ---- geometry
    row_ink = ink.sum(axis=1)
    line_runs = [r for r in _runs(row_ink > max(1, int(0.01 * ink.shape[1]))) if r[1] - r[0] >= 2]
    if not line_runs:
        line_runs = [(0, ink.shape[0])]
    main = max(line_runs, key=lambda r: (r[1] - r[0]) * int(row_ink[r[0]:r[1]].sum() > 0))
    line_h = max(1, main[1] - main[0])
    # Stroke width ~ 2 * area / perimeter. An outline's anti-aliased seam eats ~half a pixel off each side of
    # the fill, so add that back before comparing with the glyph height.
    stroke = _stem_width(ink[main[0]:main[1]]) + (1.0 if outline is not None else 0.0)

    # uppercase: glyph tops are level for capitals; x-height letters start well below the line top
    line_ink = ink[main[0]:main[1]]
    cols_with = np.flatnonzero(line_ink.any(axis=0))
    if cols_with.size:
        tops = line_ink[:, cols_with].argmax(axis=0) / line_h
        bottoms = (line_h - 1 - line_ink[::-1][:, cols_with].argmax(axis=0)) / line_h
    else:
        tops = bottoms = np.array([])
    level = float((tops < 0.12).mean()) if tops.size else 0.0
    uppercase_guess = level >= 0.6
    # descenders: only a few columns (g, p, y) reach the bottom of a mixed-case line
    has_descenders = bool(bottoms.size) and float((bottoms > 0.88).mean()) < 0.6

    # words per line from horizontal gaps between filled glyphs (outlines would close the gaps)
    occupied = line_ink.any(axis=0)
    occ = np.flatnonzero(occupied)
    words_line = 1
    if occ.size:
        seg = occupied[occ.min():occ.max() + 1]
        widths = [g[1] - g[0] for g in _runs(~seg)]
        # word spaces are the outliers among the inter-glyph gaps
        cut = max(3.0, 0.3 * line_h, 1.8 * float(np.median(widths))) if widths else 0.0
        gaps = [x for x in widths if x >= cut]
        words_line = len(gaps) + 1

    ocr = _ocr_lines(ink)
    if ocr:
        letters = [ch for ch in "".join(ocr) if ch.isalpha()]
        if len(letters) >= 3:
            uppercase_guess = sum(ch.isupper() for ch in letters) / len(letters) >= 0.9
        words_line = max(len(ln.split()) for ln in ocr)
        notes.append("Text was read on-device to check letter case and words per line.")
    else:
        notes.append("Letter case and words per line were estimated from the glyph shapes (no OCR available).")
    max_words = int(np.clip(words_line, 1, 6))

    # em size: capitals / ascender-to-baseline are ~0.72 em tall, ascender-to-descender ~0.93 em
    em = line_h / (0.93 if (has_descenders and not uppercase_guess) else 0.72)
    em_ref = em * to_ref
    ratio = stroke / em
    weight = "regular" if ratio < 0.125 else ("bold" if ratio < 0.2 else "black")
    size = min(FONT_SIZE_1080, key=lambda k: abs(np.log(em_ref / FONT_SIZE_1080[k])))
    centre = (y0 + y1) / 2 / H
    position = "top" if centre < 1 / 3 else ("middle" if centre < 2 / 3 else "bottom")

    features = {"box": is_box, "highlight": highlight is not None, "outline": outline is not None,
                "uppercase": uppercase_guess, "position": position, "weight": weight}
    nearest = _nearest_preset(features)
    notes.append("The font family can't be identified reliably; a plain sans-serif is used.")
    notes.append(f"Closest built-in look: {nearest['name']}.")

    style = CaptionStyle.model_validate({
        "preset": "custom",
        "font": "sans",
        "weight": weight,
        "uppercase": bool(uppercase_guess),
        "text_color": _hex(text.color),
        "outline_color": outline_color,
        "outline_width": outline_width,
        "box_color": box_color,
        "box_opacity": box_opacity if is_box else 0.0,
        "highlight_color": _hex(highlight.color) if highlight is not None else None,
        "position": position,
        "size": size,
        "max_words": max_words,
    })

    s1 = float(np.clip((band["strength"] - 1.5) / 4.0, 0.0, 1.0))
    s2 = float(np.clip(ring_share, 0.0, 1.0))
    s3 = float(np.clip(text.count / max(fill_total, 1.0), 0.0, 1.0))
    confidence = 0.15 + 0.35 * s1 + 0.25 * s2 + 0.2 * s3 - (0.0 if ocr else 0.05)
    confidence = round(float(np.clip(confidence, 0.05, 0.95)), 2)
    return {"style": style, "confidence": confidence, "method": "local", "notes": notes}
