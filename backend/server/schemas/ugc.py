"""Create flow: product -> script. Product-facing, no engine terminology."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from server.schemas.edit import MAX_SCRIPT_SENTENCES, MAX_SENTENCE_CHARS, _clean

Tone = Literal["casual", "energetic", "calm", "funny"]


class ProductLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str | None = Field(default=None, max_length=2000)
    note: str | None = Field(default=None, max_length=200)

    @field_validator("url", "note")
    @classmethod
    def _c(cls, v: str | None) -> str | None:
        v = _clean(v) if v is not None else None
        return v or None


class PhotoOut(BaseModel):
    id: uuid.UUID
    url: str | None = None


class ProductOut(BaseModel):
    id: uuid.UUID
    title: str
    facts: list[str] = Field(default_factory=list)
    photos: list[PhotoOut] = Field(default_factory=list)
    note: str | None = None
    source_url: str | None = None
    warnings: list[str] = Field(default_factory=list)  # e.g. link_unreadable (the product is still created)


class ScriptsCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: uuid.UUID
    length_s: Literal[15, 30, 45] = 30
    tone: Tone = "casual"


class BlockedPhrase(BaseModel):
    phrase: str
    category: Literal["health", "income", "superlative", "testimonial", "competitor"]
    reason: str  # plain words, safe to show as-is
    text: str | None = None  # the sentence that was removed (script generation)
    sentence: int | None = None  # index into the checked sentences (claim check)


class ScriptOut(BaseModel):
    id: uuid.UUID
    angle: Literal["first_look", "problem_solution", "three_reasons"]
    sentences: list[str]
    blocked: list[BlockedPhrase] = Field(default_factory=list)


class ScriptsOut(BaseModel):
    scripts: list[ScriptOut]


class ClaimCheckIn(BaseModel):
    """Re-check sentences the creator edited inline."""

    model_config = ConfigDict(extra="forbid")
    sentences: list[str] = Field(min_length=1, max_length=MAX_SCRIPT_SENTENCES)

    @field_validator("sentences")
    @classmethod
    def _s(cls, v: list[str]) -> list[str]:
        return [_clean(s)[:MAX_SENTENCE_CHARS] for s in v]


class ClaimCheckOut(BaseModel):
    ok: bool
    blocked: list[BlockedPhrase] = Field(default_factory=list)
