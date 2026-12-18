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

DEFAULT_PRESET_ID = "ink"

# One family: bold geometric sans (Plus Jakarta Sans, OFL), no outline, no box, words appear as they are spoken,
# at most two lines, over a soft full-width fade. Spoken words use text_color; the word being spoken uses
# highlight_color (a lighter tone, or sky blue); later words of the same caption are not shown yet.
_FAMILY = {"font": "geometric", "weight": "bold", "uppercase": False, "outline_color": None, "outline_width": 0.0,
           "box_color": None, "box_opacity": 0.0, "position": "bottom", "size": "m", "max_words": 12,
           "reveal": "word", "max_lines": 2}
_INK, _INK_SOFT, _SKY = "#0F172A", "#94A3B8", "#0EA5E9"
_WHITE, _WHITE_SOFT, _SKY_LIGHT = "#FFFFFF", "#8FA3BF", "#38BDF8"


def _look(pid: str, **over: Any) -> dict[str, Any]:
    return {**_FAMILY, "preset": pid, **over}


_PRESETS: list[dict[str, Any]] = [
    {"id": "ink", "name": "Ink", "hyperframes_skin": "claude",
     "style": _look("ink", text_color=_INK, highlight_color=_INK_SOFT, align="left", scrim="fade_light")},
    {"id": "sky", "name": "Sky", "hyperframes_skin": "blue-professional",
     "style": _look("sky", text_color=_INK, highlight_color=_SKY, align="left", scrim="fade_light")},
    {"id": "ink_center", "name": "Centered", "hyperframes_skin": "cartesian",
     "style": _look("ink_center", text_color=_INK, highlight_color=_INK_SOFT, align="center", scrim="fade_light")},
    {"id": "night", "name": "Night", "hyperframes_skin": "blockframe",
     "style": _look("night", text_color=_WHITE, highlight_color=_WHITE_SOFT, align="left", scrim="fade_dark")},
    {"id": "night_sky", "name": "Night Sky", "hyperframes_skin": "cobalt-grid",
     "style": _look("night_sky", text_color=_WHITE, highlight_color=_SKY_LIGHT, align="left", scrim="fade_dark")},
    {"id": "ink_line", "name": "One Line", "hyperframes_skin": "bold-poster",
     "style": _look("ink_line", text_color=_INK, highlight_color=_INK_SOFT, align="left", scrim="fade_light",
                    size="l", max_lines=1, max_words=6)},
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
