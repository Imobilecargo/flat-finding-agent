"""Commute filtering.

Strategy: one TravelTime isochrone per destination (cached on disk for a week),
then local point-in-polygon per listing — API usage is constant regardless of
listing volume. Optionally, a per-listing TfL Journey Planner call adds exact
public-transport minutes for listings that already passed (London).
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from .config import CommuteDestination, Config
from .geo import point_in_geojson

log = logging.getLogger("flatfind.commute")

ISOCHRONE_TTL_DAYS = 7
POSTCODE_RE = re.compile(r"[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}", re.I)

TT_MODES = {
    "public_transport": "public_transport",
    "driving": "driving",
    "cycling": "cycling",
    "walking": "walking",
}


class CommuteError(Exception):
    pass


def geocode_destination(dest: CommuteDestination) -> tuple[float, float]:
    """Resolve a destination to (lat, lng): explicit coords, else UK postcode via postcodes.io."""
    if dest.lat is not None and dest.lng is not None:
        return dest.lat, dest.lng
    if not dest.address:
        raise CommuteError(f"Destination {dest.name!r} needs either lat/lng or an address")
    m = POSTCODE_RE.search(dest.address)
    if not m:
        raise CommuteError(
            f"Destination {dest.name!r}: no UK postcode found in address {dest.address!r};"
            " add an explicit lat:/lng: to config.yaml"
        )
    postcode = m.group(0).replace(" ", "")
    resp = requests.get(f"https://api.postcodes.io/postcodes/{postcode}", timeout=15)
    data = resp.json()
    if data.get("status") != 200:
        raise CommuteError(f"postcodes.io lookup failed for {postcode!r}: {data.get('error')}")
    r = data["result"]
    return r["latitude"], r["longitude"]


class CommuteChecker:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._isochrones: dict[str, dict | None] = {}

    @property
    def enabled(self) -> bool:
        return bool(
            self.cfg.commute.destinations
            and self.cfg.secrets.traveltime_app_id
            and self.cfg.secrets.traveltime_api_key
        )

    def _cache_path(self, dest: CommuteDestination):
        safe = re.sub(r"\W+", "_", dest.name.lower())
        return self.cfg.cache_dir / f"isochrone_{safe}_{dest.mode}_{dest.max_minutes}.geojson"

    def _fetch_isochrone(self, dest: CommuteDestination) -> dict:
        lat, lng = geocode_destination(dest)
        mode = TT_MODES.get(dest.mode)
        if not mode:
            raise CommuteError(f"Unknown commute mode {dest.mode!r} ({', '.join(TT_MODES)})")
        # Arrive by 09:00 UK time next Monday — a representative commute.
        try:
            from zoneinfo import ZoneInfo

            uk = ZoneInfo("Europe/London")
        except (ImportError, KeyError):  # tz database missing (bare Windows Python)
            uk = timezone.utc
        now = datetime.now(uk)
        monday = now + timedelta(days=(7 - now.weekday()) % 7 or 7)
        arrival = monday.replace(hour=9, minute=0, second=0, microsecond=0)
        payload = {
            "arrival_searches": [
                {
                    "id": dest.name,
                    "coords": {"lat": lat, "lng": lng},
                    "arrival_time": arrival.isoformat(),
                    "travel_time": dest.max_minutes * 60,
                    "transportation": {"type": mode},
                }
            ]
        }
        resp = requests.post(
            "https://api.traveltimeapp.com/v4/time-map",
            json=payload,
            headers={
                "X-Application-Id": self.cfg.secrets.traveltime_app_id,
                "X-Api-Key": self.cfg.secrets.traveltime_api_key,
                "Accept": "application/geo+json",
            },
            timeout=60,
        )
        if resp.status_code != 200:
            raise CommuteError(f"TravelTime API {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    def _read_cache(self, path) -> dict | None:
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            log.warning("Corrupt isochrone cache %s (%s) — discarding", path.name, e)
            path.unlink(missing_ok=True)
            return None

    def _isochrone(self, dest: CommuteDestination) -> dict | None:
        key = dest.name
        if key in self._isochrones:
            return self._isochrones[key]
        path = self._cache_path(dest)
        geo: dict | None = None
        if path.exists() and time.time() - path.stat().st_mtime < ISOCHRONE_TTL_DAYS * 86400:
            geo = self._read_cache(path)
        if geo is None:
            try:
                geo = self._fetch_isochrone(dest)
                path.write_text(json.dumps(geo))
                log.info("Fetched isochrone for %r (%d min %s)", dest.name, dest.max_minutes, dest.mode)
            except (CommuteError, requests.RequestException) as e:
                log.error("Isochrone fetch failed for %r: %s — commute filter skipped", dest.name, e)
                if path.exists():  # stale cache beats no filter
                    geo = self._read_cache(path)
        self._isochrones[key] = geo
        return geo

    def within_commute(self, lat: float | None, lng: float | None) -> tuple[bool, list[str]]:
        """True if the point is inside EVERY destination's isochrone.
        Fails open per-destination when an isochrone is unavailable."""
        if not self.enabled or lat is None or lng is None:
            return True, []
        failures = []
        for dest in self.cfg.commute.destinations:
            geo = self._isochrone(dest)
            if geo is None:
                continue
            if not point_in_geojson(lat, lng, geo):
                failures.append(f"outside {dest.max_minutes} min of {dest.name}")
        return (not failures, failures)

    def tfl_minutes(self, from_lat: float, from_lng: float) -> dict[str, int]:
        """Exact TfL journey minutes to each public-transport destination (London)."""
        results: dict[str, int] = {}
        if not (self.cfg.commute.tfl_precision and self.cfg.secrets.tfl_app_key):
            return results
        for dest in self.cfg.commute.destinations:
            if dest.mode != "public_transport":
                continue
            try:
                lat, lng = geocode_destination(dest)
                url = (
                    f"https://api.tfl.gov.uk/Journey/JourneyResults/"
                    f"{from_lat},{from_lng}/to/{lat},{lng}"
                )
                resp = requests.get(
                    url, params={"app_key": self.cfg.secrets.tfl_app_key}, timeout=30
                )
                if resp.status_code != 200:
                    continue
                journeys = resp.json().get("journeys") or []
                if journeys:
                    results[dest.name] = min(j["duration"] for j in journeys)
            except (requests.RequestException, CommuteError, KeyError, ValueError) as e:
                # type name only — requests errors embed the URL, which carries app_key
                log.warning("TfL journey lookup failed for %r: %s", dest.name, type(e).__name__)
        return results
