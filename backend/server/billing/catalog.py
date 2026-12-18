"""Server-side billing catalog: plans (App Store product id -> tier/allowance), job costs, paywall copy, flags and the
free allowance. Served by GET /v1/config, so all of it can change without an app release.

    *** PLACEHOLDERS ***  Every product id, credit amount, job cost and the free allowance below is a placeholder until
    Saksham sets pricing and creates the products in App Store Connect. Override without a code change by setting
    BILLING_CATALOG_JSON to a JSON object; its top-level keys replace these defaults (``plans`` replaces the whole list).

``credits_per_period`` is per BILLING period of that product: annual plans carry the full-year amount (12 x monthly).
Prices are never here: the app shows StoreKit's localised ``displayPrice``.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TIER_RANK = {"starter": 1, "pro": 2, "ultimate": 3}

DEFAULT_CATALOG: dict = {
    "plans": [
        # PLACEHOLDER product ids and allowances (monthly x 12 = annual).
        {"id": "starter_monthly", "tier": "starter", "cycle": "monthly", "product_id": "com.adcut.app.starter.monthly",
         "credits_per_period": 100, "unlimited": False, "badge": None},
        {"id": "starter_annual", "tier": "starter", "cycle": "annual", "product_id": "com.adcut.app.starter.annual",
         "credits_per_period": 1200, "unlimited": False, "badge": None},
        {"id": "pro_monthly", "tier": "pro", "cycle": "monthly", "product_id": "com.adcut.app.pro.monthly",
         "credits_per_period": 300, "unlimited": False, "badge": None},
        {"id": "pro_annual", "tier": "pro", "cycle": "annual", "product_id": "com.adcut.app.pro.annual",
         "credits_per_period": 3600, "unlimited": False, "badge": "Most popular"},
        {"id": "ultimate_monthly", "tier": "ultimate", "cycle": "monthly", "product_id": "com.adcut.app.ultimate.monthly",
         "credits_per_period": 0, "unlimited": True, "badge": None},
        {"id": "ultimate_annual", "tier": "ultimate", "cycle": "annual", "product_id": "com.adcut.app.unlimited.annual",
         "credits_per_period": 0, "unlimited": True, "badge": None},
    ],
    # PLACEHOLDER job costs in credits. `broll` is published but not charged in M1 (generative b-roll is off).
    "job_costs": {"edit": 1, "revision": 1, "variant": 1, "broll": 5},
    "paywall": {
        "headline": "Edit more with AdCut Pro",
        "bullets": [
            "Clean cuts from raw footage in minutes",
            "Prompt-to-edit revisions",
            "Ad variants to test hooks",
        ],
    },
    "flags": {"editing": True, "purchases": True, "review_mode": False},
    # PLACEHOLDER: granted once per user with no entitlement, so the app is testable without a purchase.
    "free_credits": 3,
}


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    tier: Literal["starter", "pro", "ultimate"]
    cycle: Literal["monthly", "annual"]
    product_id: str = Field(min_length=1, max_length=128)
    credits_per_period: int = Field(ge=0)
    unlimited: bool = False
    badge: str | None = None


class JobCosts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit: int = Field(ge=0)
    revision: int = Field(ge=0)
    variant: int = Field(ge=0)
    broll: int = Field(ge=0)


class Paywall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    headline: str
    bullets: list[str]


class Flags(BaseModel):
    model_config = ConfigDict(extra="forbid")

    editing: bool = True
    purchases: bool = True
    review_mode: bool = False


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plans: list[Plan]
    job_costs: JobCosts
    paywall: Paywall
    flags: Flags
    free_credits: int = Field(ge=0)

    @model_validator(mode="after")
    def _unique(self) -> "Catalog":
        ids = [p.id for p in self.plans]
        products = [p.product_id for p in self.plans]
        if len(set(ids)) != len(ids) or len(set(products)) != len(products):
            raise ValueError("billing catalog: plan ids and product ids must be unique")
        return self

    def plan_for_product(self, product_id: str | None) -> Plan | None:
        return next((p for p in self.plans if p.product_id == product_id), None)

    def cost_for_kind(self, kind: str) -> int:
        return {"edit": self.job_costs.edit, "revision": self.job_costs.revision,
                "variant": self.job_costs.variant}.get(kind, 0)


@lru_cache(maxsize=8)
def _parse(override_json: str | None) -> Catalog:
    data = dict(DEFAULT_CATALOG)
    if override_json:
        override = json.loads(override_json)
        if not isinstance(override, dict):
            raise ValueError("BILLING_CATALOG_JSON must be a JSON object")
        data.update(override)
    return Catalog.model_validate(data)


def get_catalog(settings) -> Catalog:
    return _parse(settings.billing_catalog_json)
