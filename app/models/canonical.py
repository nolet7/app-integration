"""Canonical internal data model.

Defined before any connector code: every connector maps *to* and *from* these
types, so adding a second CRM (HubSpot, Dynamics) means writing a new mapping,
not touching the sync engine or the warehouse tables.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Optional

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class Entity(str, Enum):
    account = "account"
    lead = "lead"
    opportunity = "opportunity"


class LeadLifecycle(str, Enum):
    new = "new"
    working = "working"
    converted = "converted"
    disqualified = "disqualified"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    crm_id: Optional[str] = Field(None, description="Id in the CRM (system of record)")
    external_id: Optional[str] = Field(None, description="Stable id from the originating system")
    crm_modstamp: Optional[str] = Field(None, description="CRM SystemModstamp at last sync")


class Account(_Base):
    name: str = Field(min_length=1, max_length=255)
    industry: Optional[str] = None
    account_type: Optional[str] = None
    website: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    annual_revenue: Optional[float] = Field(None, ge=0)
    employees: Optional[int] = Field(None, ge=0)


class Lead(_Base):
    first_name: Optional[str] = None
    last_name: str = Field(min_length=1, max_length=80)
    company: str = Field(min_length=1, max_length=255)
    title: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    source: Optional[str] = None
    lifecycle: LeadLifecycle = LeadLifecycle.new
    rating: Optional[str] = None
    converted_account_crm_id: Optional[str] = None
    email_opt_out: Optional[bool] = None

    @field_validator("email", mode="before")
    @classmethod
    def normalise_email(cls, v):
        if not isinstance(v, str) or not v.strip():
            return None
        v = v.strip().lower()
        if not EMAIL_RE.match(v):
            raise ValueError("invalid email address")
        return v


class Opportunity(_Base):
    name: str = Field(min_length=1, max_length=120)
    account_crm_id: Optional[str] = None
    stage: str
    amount: Optional[float] = Field(None, ge=0)
    close_date: date
    probability: Optional[float] = Field(None, ge=0, le=100)
    is_closed: bool = False
    is_won: bool = False
    source: Optional[str] = None


MODELS: dict[Entity, type[_Base]] = {
    Entity.account: Account,
    Entity.lead: Lead,
    Entity.opportunity: Opportunity,
}
