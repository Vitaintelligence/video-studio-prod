"""Caption style contract shared by the API, the screenshot analyzer and the caption renderer.

Field names and value sets are a fixed client contract (the mobile app is built against them)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")

CaptionFont = Literal["geometric", "sans", "rounded", "condensed", "serif"]
CaptionWeight = Literal["regular", "bold", "black"]
CaptionPosition = Literal["bottom", "middle", "top"]
CaptionSize = Literal["s", "m", "l"]
CaptionAlign = Literal["center", "left"]
CaptionReveal = Literal["line", "word"]
CaptionScrim = Literal["none", "fade_light", "fade_dark"]
PRESET_IDS = ("ink", "sky", "ink_center", "night", "night_sky", "ink_line")  # see services/caption_styles.py
# Ids of the first preset set: still accepted so a style saved before the redesign keeps rendering.
LEGACY_PRESET_IDS = ("clean", "pop", "boxed", "karaoke", "minimal", "bold_caps")


def _hex(v: str | None, *, required: bool) -> str | None:
    if v is None:
        if required:
            raise ValueError("colour is required")
        return None
    if not isinstance(v, str) or not _HEX.match(v):
        raise ValueError("colour must be #RRGGBB")
    return v.upper()


class CaptionStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Every non-nullable field is required; the nullable colours may be omitted (= null).
    preset: str = Field(min_length=1, max_length=32)
    font: CaptionFont
    weight: CaptionWeight
    uppercase: bool
    text_color: str
    outline_color: str | None = None
    outline_width: float = Field(ge=0.0, le=8.0)  # px, relative to a 1080-wide frame
    box_color: str | None = None
    box_opacity: float = Field(ge=0.0, le=1.0)
    # Colour of the word being spoken. With reveal="word" spoken words use text_color and the current word this one.
    highlight_color: str | None = None
    position: CaptionPosition
    size: CaptionSize
    max_words: int = Field(ge=1, le=12)  # words per on-screen caption group
    # Added with the second preset set; the defaults reproduce the first set exactly.
    align: CaptionAlign = "center"
    reveal: CaptionReveal = "line"  # "word": words appear as they are spoken, later words stay hidden
    scrim: CaptionScrim = "none"  # soft full-width fade behind the caption area
    max_lines: int = Field(default=1, ge=1, le=3)  # >1: the renderer breaks lines itself, never more than this

    @field_validator("preset")
    @classmethod
    def _preset(cls, v: str) -> str:
        if v != "custom" and v not in PRESET_IDS and v not in LEGACY_PRESET_IDS:
            raise ValueError("preset must be a known preset id or 'custom'")
        return v

    @field_validator("text_color", mode="before")
    @classmethod
    def _text(cls, v):
        return _hex(v, required=True)

    @field_validator("outline_color", "box_color", "highlight_color", mode="before")
    @classmethod
    def _optional(cls, v):
        return _hex(v, required=False)


class CaptionStyleBody(BaseModel):
    """PUT /v1/me/caption-style body."""

    model_config = ConfigDict(extra="forbid")
    style: CaptionStyle


class CaptionStyleOut(BaseModel):
    style: CaptionStyle | None = None


class CaptionPresetOut(BaseModel):
    id: str
    name: str
    style: CaptionStyle


class CaptionPresetList(BaseModel):
    presets: list[CaptionPresetOut]


class CaptionAnalysisOut(BaseModel):
    style: CaptionStyle
    confidence: float = Field(ge=0.0, le=1.0)
    method: Literal["local"] = "local"
    notes: list[str] = Field(default_factory=list)
