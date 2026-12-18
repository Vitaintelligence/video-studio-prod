"""CaptionStyle -> Advanced SubStation Alpha (.ass) text, for libass burn-in (`subtitles=captions.ass`).

Pure functions on plain dicts (the edit runner receives the style as JSON in its spec), so this is unit-testable
without ffmpeg. The style dict has the CaptionStyle shape (server/schemas/caption.py).

Sizes are designed against a 1080 px reference (the short side of a 1080x1920 portrait frame) and scaled to the
real frame; PlayResX/PlayResY are set to the real frame size so every number below is in output pixels.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

# Bundled with the backend (OFL, see assets/fonts/OFL-PlusJakartaSans.txt); passed to libass via `fontsdir`.
FONTS_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
GEOMETRIC_FILES = {"bold": "PlusJakartaSans-Bold.ttf", "black": "PlusJakartaSans-ExtraBold.ttf"}

# Installed in the image (Dockerfile): fonts-dejavu-core, fonts-dejavu-extra, fonts-liberation, fonts-noto-core.
# No rounded face is installed, so "rounded" maps to Noto Sans (softer humanist shapes than DejaVu).
FONT_FAMILIES = {
    "geometric": "Plus Jakarta Sans",
    "sans": "DejaVu Sans",
    "rounded": "Noto Sans",
    "condensed": "DejaVu Sans Condensed",
    "serif": "Liberation Serif",
}
FONT_SIZE_1080 = {"s": 56, "m": 72, "l": 92}  # font px on a 1080 px short side
GEOMETRIC_SIZE_1080 = {"s": 74, "m": 86, "l": 100}  # ASS Fontsize (line height), tuned against the reference look
ALIGNMENT = {"bottom": 2, "middle": 5, "top": 8}  # ASS numpad alignment, horizontally centred
LEFT_ALIGNMENT = {"bottom": 1, "middle": 4, "top": 7}
LEFT_SIDE_MARGIN_FRACTION = 0.065
WORD_GAP_SECONDS = 0.6  # a pause this long starts a new caption page in word-reveal mode
PAGE_HOLD_SECONDS = 0.5  # a finished page stays this long (or until the next page) so it can be read
EDGE_MARGIN_FRACTION = 0.14  # keeps bottom/top captions clear of the platforms' own UI
SIDE_MARGIN_FRACTION = 0.08
REFERENCE_WIDTH = 1080


def hex_to_ass(hex_color: str, opacity: float = 1.0) -> str:
    """'#RRGGBB' + opacity (1 = opaque) -> ASS '&HAABBGGRR' (ASS alpha is inverted: 00 = opaque)."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        raise ValueError("colour must be #RRGGBB")
    r, g, b = h[0:2], h[2:4], h[4:6]
    alpha = round((1.0 - max(0.0, min(1.0, float(opacity)))) * 255)
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_timestamp(seconds: float) -> str:
    cs = round(max(seconds, 0.0) * 100)
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6_000)
    s, cs = divmod(cs, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """Make a transcribed word inert: braces open override blocks and a backslash starts \\N/\\n/\\h escapes."""
    text = " ".join(str(text).split())
    return text.replace("\\", "\u29f5").replace("{", "(").replace("}", ")")


def frame_scale(width: int, height: int) -> float:
    return min(width, height) / REFERENCE_WIDTH


def font_px(style: dict, width: int, height: int) -> int:
    table = GEOMETRIC_SIZE_1080 if style.get("font") == "geometric" else FONT_SIZE_1080
    return max(round(table.get(style.get("size", "m"), table["m"]) * frame_scale(width, height)), 8)


def side_margin(style: dict, width: int) -> int:
    return round(width * (LEFT_SIDE_MARGIN_FRACTION if style.get("align") == "left" else SIDE_MARGIN_FRACTION))


def font_file(style: dict) -> Path | None:
    if style.get("font") != "geometric":
        return None
    path = FONTS_DIR / GEOMETRIC_FILES["black" if style.get("weight") == "black" else "bold"]
    return path if path.is_file() else None


# libass draws Plus Jakarta Sans with an em of ~0.60 x the ASS Fontsize (it scales by the face's Windows
# ascent + descent, which this face sets tall). Measured on a libass render: at Fontsize 57 the em is 34.2 px.
LIBASS_EM_PER_FONTSIZE = 0.60


@lru_cache(maxsize=16)
def _pil_font(path: str, size: int):
    """Pillow font whose glyph widths match libass at ASS Fontsize `size` (Pillow's size is the em)."""
    from PIL import ImageFont

    return ImageFont.truetype(path, max(1, round(size * LIBASS_EM_PER_FONTSIZE)))


def text_width(text: str, style: dict, size: int) -> float:
    """Rendered width in px with the real font file when we have it (Pillow), else a conservative estimate."""
    path = font_file(style)
    if path is not None:
        try:
            return float(_pil_font(str(path), size).getlength(text))
        except Exception:  # pragma: no cover - Pillow missing or font unreadable: fall back to the estimate
            pass
    return len(text) * size * 0.6


def style_line(style: dict, width: int, height: int, name: str = "Caption") -> str:
    scale = frame_scale(width, height)
    font_size = font_px(style, width, height)
    text = style.get("text_color") or "#FFFFFF"
    highlight = style.get("highlight_color")
    # Karaoke (\k) paints a word in PrimaryColour once it is spoken; before that it shows SecondaryColour.
    primary = hex_to_ass(highlight or text)
    secondary = hex_to_ass(text)
    box = style.get("box_color")
    box_opacity = float(style.get("box_opacity", 0.0) or 0.0)
    outline_w = float(style.get("outline_width", 0.0) or 0.0) * scale
    if box and box_opacity > 0:
        # BorderStyle=3: libass fills an opaque box behind each line with OutlineColour; Outline = box padding.
        border_style = 3
        outline_colour = hex_to_ass(box, box_opacity)
        back_colour = hex_to_ass(box, box_opacity)
        outline = max(round(font_size * 0.22), round(outline_w, 1))
    else:
        border_style = 1
        oc = style.get("outline_color")
        outline_colour = hex_to_ass(oc) if oc else hex_to_ass("#000000", 0.0)
        back_colour = hex_to_ass("#000000", 0.0)
        outline = round(outline_w, 1) if oc else 0
    bold = -1 if style.get("weight") in ("bold", "black") else 0
    position = style.get("position", "bottom")
    left = style.get("align") == "left"
    alignment = (LEFT_ALIGNMENT if left else ALIGNMENT).get(position, 1 if left else 2)
    margin_v = 0 if position == "middle" else round(height * EDGE_MARGIN_FRACTION)
    margin_lr = side_margin(style, width)
    family = FONT_FAMILIES.get(style.get("font", "sans"), FONT_FAMILIES["sans"])
    if style.get("font") == "geometric" and style.get("weight") == "black":
        family, bold = "Plus Jakarta Sans ExtraBold", 0
    fields = [name, family, font_size, primary, secondary, outline_colour, back_colour, bold, 0, 0, 0, 100, 100, 0, 0,
              border_style, outline, 0, alignment, margin_lr, margin_lr, margin_v, 1]
    return "Style: " + ",".join(str(f) for f in fields)


def karaoke_text(words: list[dict], uppercase: bool = False) -> str:
    """'{\\k<cs>}word ...' where each duration runs from this word's start to the next word's start (the last word
    to its own end). Boundaries are rounded on the cue's own clock so per-word rounding never drifts."""
    if not words:
        return ""
    t0 = float(words[0]["start"])
    marks = [round((float(w["start"]) - t0) * 100) for w in words] + [round((float(words[-1]["end"]) - t0) * 100)]
    parts = []
    for i, w in enumerate(words):
        k = max(marks[i + 1] - marks[i], 0)
        token = escape_ass_text(w["text"])
        parts.append(f"{{\\k{k}}}{token.upper() if uppercase else token}")
    return " ".join(parts)


def plain_text(words: list[dict], uppercase: bool = False) -> str:
    text = " ".join(escape_ass_text(w["text"]) for w in words)
    return text.upper() if uppercase else text


def _display(word: dict, uppercase: bool) -> str:
    token = escape_ass_text(word["text"])
    return token.upper() if uppercase else token


def layout_pages(words: list[dict], style: dict, width: int, height: int) -> list[list[list[dict]]]:
    """Word-reveal layout: pages of at most `max_lines` lines that fit the frame width, measured with the real
    font. A page also ends on a long pause, after `max_words` words, or after a sentence end once it is over half
    full, so a caption never mixes two thoughts. Never splits a word, never reorders."""
    size = font_px(style, width, height)
    avail = width - 2 * side_margin(style, width)
    max_lines = max(1, int(style.get("max_lines", 2) or 2))
    max_words = max(1, int(style.get("max_words", 12) or 12))
    uppercase = bool(style.get("uppercase"))
    pages: list[list[list[dict]]] = []
    lines: list[list[dict]] = [[]]

    def count() -> int:
        return sum(len(ln) for ln in lines)

    def flush() -> None:
        nonlocal lines
        if count():
            pages.append([ln for ln in lines if ln])
        lines = [[]]

    for w in words:
        if not str(w.get("text", "")).strip():
            continue
        w = {"text": str(w["text"]).strip(), "start": float(w["start"]), "end": float(w["end"])}
        prev = lines[-1][-1] if lines[-1] else (lines[-2][-1] if len(lines) > 1 else None)
        if prev is not None:
            sentence_end = prev["text"][-1:] in ".!?" and count() * 2 >= max_words
            if w["start"] - prev["end"] > WORD_GAP_SECONDS or count() >= max_words or sentence_end:
                flush()
        candidate = " ".join(_display(x, uppercase) for x in [*lines[-1], w])
        if lines[-1] and text_width(candidate, style, size) > avail:
            if len(lines) >= max_lines:
                flush()
            else:
                lines.append([])
        lines[-1].append(w)
    flush()
    return pages


def _reveal_text(page: list[list[dict]], current: int, style: dict) -> str:
    """Words before `current` in text_color, word `current` in highlight_color, later words fully transparent
    (they still take their space, so nothing shifts as words appear). current = -1 -> every word spoken."""
    uppercase = bool(style.get("uppercase"))
    spoken = hex_to_ass(style.get("text_color") or "#FFFFFF")[4:]
    now = hex_to_ass(style.get("highlight_color") or style.get("text_color") or "#FFFFFF")[4:]
    out_lines, i = [], 0
    for line in page:
        parts = []
        for w in line:
            if current < 0 or i < current:
                tag = f"{{\\1a&H00&\\1c&H{spoken}&}}"
            elif i == current:
                tag = f"{{\\1a&H00&\\1c&H{now}&}}"
            else:
                tag = "{\\1a&HFF&}"
            parts.append(tag + _display(w, uppercase))
            i += 1
        out_lines.append(" ".join(parts))
    return "\\N".join(out_lines)


def reveal_events(pages: list[list[list[dict]]], style: dict) -> list[tuple[float, float, str]]:
    events: list[tuple[float, float, str]] = []
    for n, page in enumerate(pages):
        flat = [w for line in page for w in line]
        next_start = pages[n + 1][0][0]["start"] if n + 1 < len(pages) else None
        page_end = flat[-1]["end"] + PAGE_HOLD_SECONDS
        if next_start is not None:
            page_end = min(page_end, next_start) if next_start - flat[-1]["end"] > WORD_GAP_SECONDS else next_start
        for i, w in enumerate(flat):
            end = flat[i + 1]["start"] if i + 1 < len(flat) else w["end"]
            end = min(max(end, w["start"] + 0.01), page_end)
            events.append((w["start"], end, _reveal_text(page, i, style)))
        if page_end > flat[-1]["end"]:
            events.append((max(flat[-1]["end"], events[-1][0] + 0.01), page_end, _reveal_text(page, -1, style)))
    return [e for e in events if e[1] > e[0]]


def build_ass(cues: list[dict], style: dict, width: int, height: int) -> str:
    """`cues` = [{"start", "end", "words": [{"text", "start", "end"}, ...]}, ...] (see group_caption_words)."""
    uppercase = bool(style.get("uppercase"))
    karaoke = bool(style.get("highlight_color"))
    word_reveal = style.get("reveal") == "word"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        f"WrapStyle: {2 if word_reveal else 0}",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: None",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        style_line(style, width, height),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if word_reveal:
        words = [w for c in cues for w in (c.get("words") or [])]
        for start, end, text in reveal_events(layout_pages(words, style, width, height), style):
            lines.append(f"Dialogue: 0,{ass_timestamp(start)},{ass_timestamp(end)},Caption,,0,0,0,,{text}")
        return "\n".join(lines) + "\n"
    for c in cues:
        words = c.get("words") or []
        if not words:
            continue
        text = karaoke_text(words, uppercase) if karaoke else plain_text(words, uppercase)
        lines.append(f"Dialogue: 0,{ass_timestamp(c['start'])},{ass_timestamp(c['end'])},Caption,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"
