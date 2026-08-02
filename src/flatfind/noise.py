"""Main-road proximity — a free, systematic noise proxy from OpenStreetMap.

Google exposes no road-traffic/noise API, but OSM classifies every road:
trunk/primary = A-roads (Upper Street, City Road...), secondary = B-roads.
One Overpass query per fortnight caches all main-road geometry covering the
search area; each listing then gets a local point-to-road distance at zero
API cost — the same cache-then-compute pattern as the commute isochrone.

Fails open everywhere: no coverage, Overpass down, or missing coordinates
simply mean listings go un-annotated.
"""

from __future__ import annotations

import json
import logging
import math
import time

import requests

from .config import Config
from .models import Listing

log = logging.getLogger("flatfind.noise")

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
HIGHWAY_FILTER = "^(trunk|primary|secondary)(_link)?$"
CACHE_TTL_DAYS = 14
MARGIN_DEG = 0.03  # ~3 km padding around known listings
M_PER_DEG_LAT = 111_320.0

ROAD_LABELS = {
    "trunk": "A-road", "trunk_link": "A-road",
    "primary": "A-road", "primary_link": "A-road",
    "secondary": "B-road", "secondary_link": "B-road",
}
MAJOR_CLASSES = {"trunk", "trunk_link", "primary", "primary_link"}


def _segment_distance_m(lat: float, lng: float, a: dict, b: dict) -> float:
    """Point-to-segment distance via local equirectangular projection —
    accurate to well under a metre at London scales."""
    cos_lat = math.cos(math.radians(lat))
    ax = (a["lon"] - lng) * cos_lat * M_PER_DEG_LAT
    ay = (a["lat"] - lat) * M_PER_DEG_LAT
    bx = (b["lon"] - lng) * cos_lat * M_PER_DEG_LAT
    by = (b["lat"] - lat) * M_PER_DEG_LAT
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg_len_sq))
    return math.hypot(ax + t * dx, ay + t * dy)


class RoadNoise:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._cache: dict | None = None
        self._fetch_failed = False

    @property
    def enabled(self) -> bool:
        return self.cfg.noise.enabled

    def _cache_path(self):
        return self.cfg.cache_dir / "main_roads.json"

    def _load_cache(self) -> dict | None:
        if self._cache is not None:
            return self._cache
        path = self._cache_path()
        if path.exists():
            try:
                self._cache = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                log.warning("Corrupt roads cache (%s) — discarding", e)
                path.unlink(missing_ok=True)
        return self._cache

    def _covers(self, cache: dict | None, lat: float, lng: float) -> bool:
        if not cache:
            return False
        s, w, n, e = cache["bbox"]
        fresh = time.time() - cache.get("fetched_at", 0) < CACHE_TTL_DAYS * 86400
        return fresh and (s <= lat <= n) and (w <= lng <= e)

    def _fetch(self, bbox: tuple[float, float, float, float]) -> list | None:
        s, w, n, e = bbox
        query = (
            f'[out:json][timeout:60];way["highway"~"{HIGHWAY_FILTER}"]'
            f"({s:.4f},{w:.4f},{n:.4f},{e:.4f});out tags geom;"
        )
        for endpoint in OVERPASS_ENDPOINTS:
            try:
                resp = requests.post(endpoint, data={"data": query}, timeout=90)
                if resp.status_code != 200:
                    continue
                elements = resp.json().get("elements", [])
                roads = [
                    {
                        "name": el.get("tags", {}).get("name", "unnamed road"),
                        "class": el.get("tags", {}).get("highway", ""),
                        "points": [
                            {"lat": p["lat"], "lon": p["lon"]}
                            for p in el.get("geometry") or []
                        ],
                    }
                    for el in elements
                    if el.get("geometry")
                ]
                log.info("Fetched %d main-road segments from OSM", len(roads))
                return roads
            except (requests.RequestException, ValueError) as e:
                log.warning("Overpass %s failed: %s", endpoint, type(e).__name__)
        return None

    def _ensure_coverage(self, lat: float, lng: float) -> dict | None:
        cache = self._load_cache()
        if self._covers(cache, lat, lng):
            return cache
        if self._fetch_failed:  # one fetch attempt per process — don't hammer
            return cache
        # Grow the bbox to include this point plus margin (union with existing).
        if cache:
            s, w, n, e = cache["bbox"]
            bbox = (
                min(s, lat - MARGIN_DEG), min(w, lng - MARGIN_DEG),
                max(n, lat + MARGIN_DEG), max(e, lng + MARGIN_DEG),
            )
        else:
            bbox = (lat - MARGIN_DEG, lng - MARGIN_DEG, lat + MARGIN_DEG, lng + MARGIN_DEG)
        roads = self._fetch(bbox)
        if roads is None:
            self._fetch_failed = True
            return cache  # stale coverage beats none
        cache = {"bbox": list(bbox), "fetched_at": time.time(), "roads": roads}
        try:
            self._cache_path().write_text(json.dumps(cache))
        except OSError as e:
            log.warning("Could not write roads cache: %s", e)
        self._cache = cache
        return cache

    def annotate(self, listing: Listing) -> None:
        """Attach {name, class, label, distance_m} of the nearest main road."""
        if not self.enabled or listing.lat is None or listing.lng is None:
            return
        cache = self._ensure_coverage(listing.lat, listing.lng)
        if not cache or not cache.get("roads"):
            return
        best: dict | None = None
        for road in cache["roads"]:
            points = road["points"]
            for i in range(len(points) - 1):
                d = _segment_distance_m(listing.lat, listing.lng, points[i], points[i + 1])
                if best is None or d < best["distance_m"]:
                    best = {
                        "name": road["name"],
                        "class": road["class"],
                        "label": ROAD_LABELS.get(road["class"], "main road"),
                        "distance_m": round(d),
                    }
        listing.nearest_road = best

    def too_close(self, listing: Listing) -> tuple[bool, str | None]:
        """Hard-cutoff check: is this listing effectively ON an A-road?"""
        cutoff = self.cfg.noise.hard_cutoff_m
        road = listing.nearest_road
        if not cutoff or not road:
            return False, None
        if road["class"] in MAJOR_CLASSES and road["distance_m"] < cutoff:
            return True, (
                f"{road['distance_m']}m from {road['name']}"
                f" ({road['label']}) — inside the {cutoff}m noise cutoff"
            )
        return False, None
