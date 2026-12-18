"""Built-in caption looks (our own designs) and per-user caption-style storage.

`hyperframes_skin` records the closest HyperFrames caption skin id (Apache-2.0, vendored under
openmontage/.agents/skills/hyperframes-creative/frame-presets/) for a future HTML caption renderer.
It is a reference by id only: nothing is copied out of HyperFrames, and it is not part of CaptionStyle.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from server.db.models import UserSettings, utcnow
from server.schemas.caption import PRESET_IDS, CaptionStyle

DEFAULT_PRESET_ID = "clean"

_PRESETS: list[dict[str, Any]] = [
    {
        "id": "clean", "name": "Clean", "hyperframes_skin": "claude",
        "style": {"preset": "clean", "font": "sans", "weight": "bold", "uppercase": False, "text_color": "#FFFFFF",
                  "outline_color": "#000000", "outline_width": 3.0, "box_color": None, "box_opacity": 0.0,
                  "highlight_color": None, "position": "bottom", "size": "m", "max_words": 4},
    },
    {
        "id": "pop", "name": "Pop", "hyperframes_skin": "blue-professional",
        "style": {"preset": "pop", "font": "sans", "weight": "black", "uppercase": False, "text_color": "#FFFFFF",
                  "outline_color": "#000000", "outline_width": 4.0, "box_color": None, "box_opacity": 0.0,
                  "highlight_color": "#38BDF8", "position": "middle", "size": "l", "max_words": 3},
    },
    {
        "id": "boxed", "name": "Boxed", "hyperframes_skin": "bold-poster",
        "style": {"preset": "boxed", "font": "sans", "weight": "bold", "uppercase": False, "text_color": "#111111",
                  "outline_color": None, "outline_width": 0.0, "box_color": "#FFFFFF", "box_opacity": 1.0,
                  "highlight_color": None, "position": "bottom", "size": "m", "max_words": 4},
    },
    {
        "id": "karaoke", "name": "Karaoke", "hyperframes_skin": "biennale-yellow",
        "style": {"preset": "karaoke", "font": "rounded", "weight": "bold", "uppercase": False, "text_color": "#FFFFFF",
                  "outline_color": "#000000", "outline_width": 3.0, "box_color": None, "box_opacity": 0.0,
                  "highlight_color": "#FFD60A", "position": "bottom", "size": "m", "max_words": 4},
    },
    {
        "id": "minimal", "name": "Minimal", "hyperframes_skin": "cartesian",
        "style": {"preset": "minimal", "font": "sans", "weight": "regular", "uppercase": False, "text_color": "#FFFFFF",
                  "outline_color": "#000000", "outline_width": 1.5, "box_color": None, "box_opacity": 0.0,
                  "highlight_color": None, "position": "bottom", "size": "s", "max_words": 5},
    },
    {
        "id": "bold_caps", "name": "Bold Caps", "hyperframes_skin": "blockframe",
        "style": {"preset": "bold_caps", "font": "condensed", "weight": "black", "uppercase": True,
                  "text_color": "#FFFFFF", "outline_color": "#000000", "outline_width": 5.0, "box_color": None,
                  "box_opacity": 0.0, "highlight_color": None, "position": "middle", "size": "l", "max_words": 2},
    },
]

# Validate the built-ins once at import time: a broken preset must fail loudly, never reach a client.
for _p in _PRESETS:
    CaptionStyle.model_validate(_p["style"])
assert tuple(p["id"] for p in _PRESETS) == PRESET_IDS


def list_presets() -> list[dict[str, Any]]:
    """Every preset as {id, name, style, hyperframes_skin} (copies; callers may mutate)."""
    return [{**p, "style": dict(p["style"])} for p in _PRESETS]


def preset(preset_id: str) -> dict[str, Any] | None:
    return next(({**p, "style": dict(p["style"])} for p in _PRESETS if p["id"] == preset_id), None)


def preset_style(preset_id: str) -> CaptionStyle:
    p = preset(preset_id) or preset(DEFAULT_PRESET_ID)
    assert p is not None
    return CaptionStyle.model_validate(p["style"])


# --------------------------------------------------------------------------- per-user storage
def get_user_style(session: Session, user_id: str) -> CaptionStyle | None:
    row = session.get(UserSettings, user_id)
    if row is None or not row.caption_style:
        return None
    try:
        return CaptionStyle.model_validate(row.caption_style)
    except ValueError:
        return None  # a stored style that no longer validates is treated as "not set", never a 500


def set_user_style(session: Session, user_id: str, style: CaptionStyle) -> CaptionStyle:
    row = session.get(UserSettings, user_id)
    data = style.model_dump(mode="json")
    if row is None:
        session.add(UserSettings(user_id=user_id, caption_style=data, updated_at=utcnow()))
    else:
        row.caption_style = data
        row.updated_at = utcnow()
    session.commit()
    return style
