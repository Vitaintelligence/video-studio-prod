"""Billing / config wire shapes (BILLING_CONTRACT_M1). Names and shapes are fixed: the app is built against them."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PlanOut(BaseModel):
    id: str
    tier: Literal["starter", "pro", "ultimate"]
    cycle: Literal["monthly", "annual"]
    product_id: str
    credits_per_period: int
    unlimited: bool
    badge: str | None


class JobCostsOut(BaseModel):
    edit: int
    revision: int
    variant: int
    broll: int


class PaywallOut(BaseModel):
    headline: str
    bullets: list[str]


class FlagsOut(BaseModel):
    editing: bool
    purchases: bool
    review_mode: bool


class ConfigOut(BaseModel):
    plans: list[PlanOut]
    job_costs: JobCostsOut
    paywall: PaywallOut
    flags: FlagsOut
    caption_presets_url: str


class EntitlementOut(BaseModel):
    active: bool
    tier: Literal["starter", "pro", "ultimate"] | None
    product_id: str | None
    expires_at: str | None
    will_renew: bool
    environment: str | None


class CreditsOut(BaseModel):
    balance: int
    unlimited: bool
    period_allowance: int
    period_ends_at: str | None


class LedgerEntryOut(BaseModel):
    id: str
    delta: int
    reason: Literal["grant_period", "reserve", "refund", "settle", "admin"]
    ref: str | None
    created_at: str


class AccountOut(BaseModel):
    entitlement: EntitlementOut
    credits: CreditsOut
    ledger: list[LedgerEntryOut]


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signed_transactions: list[str] = Field(min_length=1, max_length=20)
