"""Pydantic model every source normalises into before touching the DB.
Invalid rows are quarantined in the `rejects` table instead of polluting leads."""

import json
from typing import Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

from core import db


class LeadIn(BaseModel):
    place_id: str = Field(min_length=1)
    business_name: str = Field(min_length=1)
    category: str = ""
    locality: str = ""
    region: str = ""
    country: str = ""
    address: str = ""
    phone: str = ""
    website: str = ""
    email: str = ""
    rating: Optional[float] = Field(default=None, ge=0, le=5)
    reviews: Optional[int] = Field(default=None, ge=0)
    business_status: str = ""
    maps_url: str = ""
    lead_score: int = 0
    qualification: str = "Cold"
    source: str = "google_maps"
    batch_id: str = ""
    campaign_id: Optional[int] = None
    industry: str = ""

    @field_validator("business_name", "category", "locality", "address", mode="before")
    @classmethod
    def _strip(cls, v):
        return (v or "").strip() if isinstance(v, str) or v is None else v

    @field_validator("website", mode="before")
    @classmethod
    def _website(cls, v):
        v = (v or "").strip()
        return v if (not v or v.startswith(("http://", "https://"))) else "https://" + v


def validate_lead(row: dict, source: str = ""):
    """Returns (LeadIn | None, error | None); quarantines failures."""
    try:
        return LeadIn(**row), None
    except ValidationError as e:
        err = e.errors()[0]
        msg = f"{'.'.join(map(str, err['loc']))}: {err['msg']}"
        with db.connect() as conn:
            conn.execute("INSERT INTO rejects(source, reason, payload) VALUES (?,?,?)",
                         (source or row.get("source", ""), msg, json.dumps(row, default=str)[:5000]))
        return None, msg
