"""CaptionStyle -> Advanced SubStation Alpha (.ass) text, for libass burn-in (`subtitles=captions.ass`).

Pure functions on plain dicts (the edit runner receives the style as JSON in its spec), so this is unit-testable
without ffmpeg. The style dict has the CaptionStyle shape (server/schemas/caption.py).

Sizes are designed against a 1080 px reference (the short side of a 1080x1920 portrait frame) and scaled to the
real frame; PlayResX/PlayResY are set to the real frame size so every number below is in output pixels.
"""

from __future__ import annotations

# Installed in the image (Dockerfile): fonts-dejavu-core, fonts-dejavu-extra, fonts-liberation, fonts-noto-core.
# No rounded face is installed, so "rounded" maps to Noto Sans (softer humanist shapes than DejaVu).
FONT_FAMILIES = {
    "sans": "DejaVu Sans",
    "rounded": "Noto Sans",
    "condensed": "DejaVu Sans Condensed",
    "serif": "Liberation Serif",
}
FONT_SIZE_1080 = {"s": 56, "m": 72, "l": 92}  # font px on a 1080 px short side
ALIGNMENT = {"bottom": 2, "middle": 5, "top": 8}  # ASS numpad alignment, horizontally centred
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


def style_line(style: dict, width: int, height: int, name: str = "Caption") -> str:
    scale = frame_scale(width, height)
    font_size = max(round(FONT_SIZE_1080.get(style.get("size", "m"), FONT_SIZE_1080["m"]) * scale), 8)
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
    alignment = ALIGNMENT.get(style.get("position", "bottom"), 2)
    margin_v = 0 if alignment == 5 else round(height * EDGE_MARGIN_FRACTION)
    margin_lr = round(width * SIDE_MARGIN_FRACTION)
    family = FONT_FAMILIES.get(style.get("font", "sans"), FONT_FAMILIES["sans"])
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


def build_ass(cues: list[dict], style: dict, width: int, height: int) -> str:
    """`cues` = [{"start", "end", "words": [{"text", "start", "end"}, ...]}, ...] (see group_caption_words)."""
    uppercase = bool(style.get("uppercase"))
    karaoke = bool(style.get("highlight_color"))
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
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
    for c in cues:
        words = c.get("words") or []
        if not words:
            continue
        text = karaoke_text(words, uppercase) if karaoke else plain_text(words, uppercase)
        lines.append(f"Dialogue: 0,{ass_timestamp(c['start'])},{ass_timestamp(c['end'])},Caption,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"
