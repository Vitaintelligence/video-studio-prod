"""Product-facing schemas for projects, assets and edits. No engine terminology."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from server.schemas.caption import CaptionStyle
from server.schemas.generation import AspectRatio, GenerationError, StatusLiteral

Platform = Literal["tiktok", "meta", "reels", "shorts"]
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(v: str) -> str:
    return _CTRL.sub("", v).strip()


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        v = _clean(v)
        if not v:
            raise ValueError("name is required")
        return v


class AssetOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID | None
    filename: str
    content_type: str
    purpose: str
    size_bytes: int | None
    status: Literal["pending", "uploaded"]
    created_at: datetime


class CutRange(BaseModel):
    source: int = Field(ge=0, le=9)
    start: float = Field(ge=0)
    end: float = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self):
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class RestoreRangeCreate(CutRange):
    model_config = ConfigDict(extra="forbid")


class VersionOut(BaseModel):
    """One version of an edit: the original (version 1) or a prompt-to-edit revision."""

    id: uuid.UUID
    version: int
    instruction: str
    status: StatusLiteral
    progress: int
    output_url: str | None = None
    thumbnail_url: str | None = None
    kept_ranges: list[CutRange] = Field(default_factory=list)
    created_at: datetime


class VariantInfo(BaseModel):
    strategy: str
    label: str


MAX_SCRIPT_SENTENCES = 40
MAX_SENTENCE_CHARS = 300
MAX_SCRIPT_CHARS = 4000


class ScriptIn(BaseModel):
    """The script the creator read, one entry per sentence (Auto Director input)."""

    model_config = ConfigDict(extra="forbid")
    sentences: list[str] = Field(min_length=1, max_length=MAX_SCRIPT_SENTENCES)

    @field_validator("sentences")
    @classmethod
    def _s(cls, v: list[str]) -> list[str]:
        out = []
        for s in v:
            s = " ".join(_clean(s).split())
            if not s:
                raise ValueError("sentences must not be empty")
            if len(s) > MAX_SENTENCE_CHARS:
                raise ValueError(f"each sentence must be at most {MAX_SENTENCE_CHARS} characters")
            out.append(s)
        if sum(len(s) for s in out) > MAX_SCRIPT_CHARS:
            raise ValueError(f"the script must be at most {MAX_SCRIPT_CHARS} characters")
        return out


class EditCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    project_name: str | None = Field(default=None, min_length=1, max_length=120)
    asset_ids: list[uuid.UUID] = Field(min_length=1, max_length=10)
    instruction: str = Field(min_length=8, max_length=2000)
    platform: Platform = "tiktok"
    aspect_ratio: AspectRatio = "9:16"
    duration_target_seconds: int | None = Field(default=None, ge=5, le=90)
    cta_text: str | None = Field(default=None, max_length=60)
    brand_kit_id: uuid.UUID | None = None
    # Optional caption look; when absent the user's saved style (PUT /v1/me/caption-style) is used, if any.
    caption_style: CaptionStyle | None = None
    # True forces captions on even if the instruction does not ask for them; False forces them off.
    captions: bool | None = None
    # Auto Director: the script that was read. With a script the edit removes false starts, repeats, fillers,
    # off-script talk and dead air and keeps the best take of each sentence; director=false keeps today's behaviour.
    script: ScriptIn | None = None
    director: bool | None = None

    @field_validator("project_name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return ProjectCreate(name=v).name if v is not None else None

    @model_validator(mode="after")
    def _project(self):
        if self.project_id is not None and self.project_name is not None:
            raise ValueError("project_name is only valid without project_id")
        return self

    @field_validator("instruction")
    @classmethod
    def _i(cls, v: str) -> str:
        v = _clean(v)
        if len(v) < 8:
            raise ValueError("instruction is too short")
        return v


class InstructionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instruction: str = Field(min_length=4, max_length=2000)

    @field_validator("instruction")
    @classmethod
    def _i(cls, v: str) -> str:
        v = _clean(v)
        if len(v) < 4:
            raise ValueError("instruction is too short")
        return v


class VariantsCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(default=3, ge=1, le=5)
    strategy: str = Field(default="hooks", max_length=32)


class EditAccepted(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID | None
    status: StatusLiteral
    progress: int
    poll_url: str


class EditSourceOut(BaseModel):
    asset_id: uuid.UUID
    filename: str
    duration_seconds: float | None = None
    playback_url: str | None = None


class DirectorKeptOut(BaseModel):
    source: int
    start: float
    end: float
    sentence: int | None = None
    kind: Literal["script", "adlib", "restored"] = "script"
    text: str = ""


class DirectorRemovedOut(BaseModel):
    """A removed source range. POST /v1/edits/{id}/restore with {source, start, end} brings it back."""

    source: int
    start: float
    end: float
    reason: Literal["false_start", "repeat", "filler", "silence", "offscript"]
    sentence: int | None = None
    text: str = ""
    restored: bool = False


class DirectorAttemptOut(BaseModel):
    id: str
    source: int
    start: float
    end: float
    coverage: float
    score: float
    status: Literal["kept", "false_start", "repeat"]


class DirectorSentenceOut(BaseModel):
    index: int
    text: str
    chosen: str | None = None
    attempts: list[DirectorAttemptOut] = Field(default_factory=list)


class DirectorOut(BaseModel):
    """What the Auto Director kept and removed ("Show what we removed")."""

    before_seconds: float
    after_seconds: float
    removed_by_reason: dict[str, float] = Field(default_factory=dict)
    kept: list[DirectorKeptOut] = Field(default_factory=list)
    removed: list[DirectorRemovedOut] = Field(default_factory=list)
    sentences: list[DirectorSentenceOut] = Field(default_factory=list)


class EditOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID | None
    kind: Literal["edit", "revision", "variant"]
    parent_id: uuid.UUID | None
    version: int | None
    status: StatusLiteral
    progress: int
    stage: str | None
    display_stage: str | None
    instruction: str
    platform: str | None
    aspect_ratio: str
    duration_target_seconds: int
    duration_seconds: float | None = None
    variant: VariantInfo | None = None
    output_url: str | None = None
    thumbnail_url: str | None = None
    warnings: list[str] = Field(default_factory=list)
    insights: dict[str, float | int | bool] = Field(default_factory=dict)  # e.g. retakes_removed
    kept_ranges: list[CutRange] = Field(default_factory=list)
    sources: list[EditSourceOut] = Field(default_factory=list)
    director: DirectorOut | None = None  # only for Auto Director edits
    error: GenerationError | None = None
    versions: list[VersionOut] = Field(default_factory=list)
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime


class EditList(BaseModel):
    items: list[EditOut]


class ProjectOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime
    edit_count: int = 0
    latest_edit: EditOut | None = None


class ProjectDetail(ProjectOut):
    assets: list[AssetOut] = Field(default_factory=list)
    edits: list[EditOut] = Field(default_factory=list)


class ProjectList(BaseModel):
    items: list[ProjectOut]
