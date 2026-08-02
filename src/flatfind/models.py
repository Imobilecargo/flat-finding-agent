"""Normalized listing model shared by all portal adapters."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field


@dataclass
class Listing:
    portal: str
    pid: str
    url: str

    price_pcm: int | None = None
    beds: int | None = None
    baths: int | None = None
    property_type: str | None = None
    address: str | None = None
    outcode: str | None = None
    incode: str | None = None
    lat: float | None = None
    lng: float | None = None

    summary: str | None = None
    description: str | None = None
    key_features: list[str] = field(default_factory=list)
    furnish_type: str | None = None
    available_date: str | None = None  # ISO date string when parseable
    deposit: int | None = None
    let_type: str | None = None
    size_sqft: int | None = None

    agent_name: str | None = None
    agent_branch: str | None = None
    agent_phone: str | None = None
    agent_branch_url: str | None = None
    landlord_name: str | None = None

    images: list[str] = field(default_factory=list)
    stations: list[dict] = field(default_factory=list)

    first_visible: str | None = None
    listing_reason: str | None = None  # "new" | "price_reduced" | ...
    let_agreed: bool = False
    enriched: bool = False

    # Filled by the pipeline
    commute_minutes: dict[str, int] = field(default_factory=dict)
    nearest_road: dict | None = None  # {name, class, label, distance_m} from noise.py
    score: int | None = None
    score_reasons: str | None = None

    @property
    def uid(self) -> str:
        return f"{self.portal}:{self.pid}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "Listing":
        data = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def display_price(self) -> str:
        return f"£{self.price_pcm:,} pcm" if self.price_pcm else "price unknown"

    def one_line(self) -> str:
        bits = [self.display_price()]
        if self.beds is not None:
            bits.append(f"{self.beds} bed")
        if self.property_type:
            bits.append(self.property_type.lower())
        if self.address:
            bits.append(f"— {self.address}")
        return " ".join(bits)
