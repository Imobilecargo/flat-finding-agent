"""Hard filters — cheap, deterministic checks applied before any LLM call."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from .config import Filters
from .models import Listing


def hard_filter(listing: Listing, filters: Filters) -> tuple[bool, list[str]]:
    """Returns (passes, reasons_for_rejection)."""
    reasons: list[str] = []

    if listing.let_agreed:
        reasons.append("already let agreed")

    price = listing.price_pcm
    if price is not None:
        if filters.max_price_pcm is not None and price > filters.max_price_pcm:
            reasons.append(f"price £{price:,} > max £{filters.max_price_pcm:,}")
        if filters.min_price_pcm is not None and price < filters.min_price_pcm:
            reasons.append(f"price £{price:,} < min £{filters.min_price_pcm:,} (scam guard)")

    beds = listing.beds
    if beds is not None:
        if filters.min_beds is not None and beds < filters.min_beds:
            reasons.append(f"{beds} beds < min {filters.min_beds}")
        if filters.max_beds is not None and beds > filters.max_beds:
            reasons.append(f"{beds} beds > max {filters.max_beds}")

    if filters.furnished != "any" and listing.furnish_type:
        ft = listing.furnish_type.lower()
        # Rightmove values: "Furnished", "Unfurnished", "Part furnished", "Furnished or unfurnished"
        flexible = "or" in ft
        if not flexible:
            if filters.furnished == "furnished" and "unfurnished" in ft:
                reasons.append("unfurnished (want furnished)")
            if filters.furnished == "unfurnished" and "unfurnished" not in ft:
                reasons.append(f"{listing.furnish_type} (want unfurnished)")

    if filters.available_within_days is not None and listing.available_date:
        try:
            available = datetime.strptime(listing.available_date, "%Y-%m-%d").date()
            latest = date.today() + timedelta(days=filters.available_within_days)
            if available > latest:
                reasons.append(f"not available until {listing.available_date}")
        except ValueError:
            pass

    if filters.exclude_keywords:
        haystack = " ".join(
            filter(
                None,
                [
                    listing.summary,
                    listing.description,
                    listing.property_type,
                    listing.address,
                    " ".join(str(f) for f in listing.key_features),
                ],
            )
        ).lower()
        for kw in filters.exclude_keywords:
            if kw.lower() in haystack:
                reasons.append(f"matched excluded keyword: {kw!r}")

    return (not reasons, reasons)
