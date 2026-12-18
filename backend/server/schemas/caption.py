"""Caption style contract shared by the API, the screenshot analyzer and the caption renderer.

Field names and value sets are a fixed client contract (the mobile app is built against them)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")

CaptionFont = Literal["sans", "rounded", "condensed", "serif"]
CaptionWeight = Literal["regular", "bold", "black"]
CaptionPosition = Literal["bottom", "middle", "top"]
CaptionSize = Literal["s", "m", "l"]
PRESET_IDS = ("clean", "pop", "boxed", "karaoke", "minimal", "bold_caps")  # see services/caption_styles.py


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
    highlight_color: str | None = None  # colour of the word being spoken
    position: CaptionPosition
    size: CaptionSize
    max_words: int = Field(ge=1, le=6)  # words per on-screen line group

    @field_validator("preset")
    @classmethod
    def _preset(cls, v: str) -> str:
        if v != "custom" and v not in PRESET_IDS:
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
