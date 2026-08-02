"""Road-noise proxy: geometry, annotation, hard cutoff, fail-open behavior."""

import json
import time

from flatfind.noise import RoadNoise, _segment_distance_m

from .test_pipeline import card, make_cfg

# ~0.00090° latitude ≈ 100 m
LAT_100M = 0.000898


def road_cache(cfg, roads, bbox=(51.0, -1.0, 52.0, 1.0)):
    (cfg.cache_dir / "main_roads.json").write_text(
        json.dumps({"bbox": list(bbox), "fetched_at": time.time(), "roads": roads})
    )


def upper_street(cls="primary"):
    # A north-south segment at lng 0.0, lat 51.53..51.55
    return {
        "name": "Upper Street",
        "class": cls,
        "points": [{"lat": 51.53, "lon": 0.0}, {"lat": 51.55, "lon": 0.0}],
    }


def test_segment_distance_accuracy():
    a, b = {"lat": 51.53, "lon": 0.0}, {"lat": 51.55, "lon": 0.0}
    # Point 100 m east of the line's midpoint (longitude scaled by cos(lat)).
    import math

    lng_100m = 0.000898 / math.cos(math.radians(51.54))
    d = _segment_distance_m(51.54, lng_100m, a, b)
    assert 95 <= d <= 105
    # Beyond the segment's end, distance is to the endpoint.
    d_end = _segment_distance_m(51.56, 0.0, a, b)
    assert 1050 <= d_end <= 1180


def test_annotate_finds_nearest_road(tmp_path):
    cfg = make_cfg(tmp_path)
    noise = RoadNoise(cfg)
    road_cache(cfg, [upper_street(), {
        "name": "Essex Road", "class": "secondary",
        "points": [{"lat": 51.54, "lon": 0.01}, {"lat": 51.55, "lon": 0.01}],
    }])
    listing = card("1")
    listing.lat, listing.lng = 51.54, 0.0002  # ~14 m from Upper Street
    noise.annotate(listing)
    assert listing.nearest_road["name"] == "Upper Street"
    assert listing.nearest_road["label"] == "A-road"
    assert listing.nearest_road["distance_m"] <= 20


def test_hard_cutoff_only_for_a_roads(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.noise.hard_cutoff_m = 30
    noise = RoadNoise(cfg)

    listing = card("2")
    listing.nearest_road = {"name": "Upper Street", "class": "primary",
                            "label": "A-road", "distance_m": 14}
    close, why = noise.too_close(listing)
    assert close and "Upper Street" in why

    listing.nearest_road = {"name": "Essex Road", "class": "secondary",
                            "label": "B-road", "distance_m": 14}
    close, _ = noise.too_close(listing)
    assert not close  # B-roads inform the scorer but never hard-reject

    listing.nearest_road = {"name": "Upper Street", "class": "primary",
                            "label": "A-road", "distance_m": 60}
    close, _ = noise.too_close(listing)
    assert not close


def test_fail_open_when_overpass_down(tmp_path, monkeypatch):
    import flatfind.noise as noise_mod

    cfg = make_cfg(tmp_path)
    noise = RoadNoise(cfg)

    def boom(*a, **kw):
        raise noise_mod.requests.ConnectionError("down")

    monkeypatch.setattr(noise_mod.requests, "post", boom)
    listing = card("3")
    listing.lat, listing.lng = 51.54, -0.1
    noise.annotate(listing)  # must not raise
    assert listing.nearest_road is None
    assert not noise.too_close(listing)[0]
    # Second annotate must not re-attempt the fetch (one try per process).
    calls = []
    monkeypatch.setattr(noise_mod.requests, "post", lambda *a, **kw: calls.append(1))
    noise.annotate(listing)
    assert calls == []


def test_disabled_noise_skips_everything(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.noise.enabled = False
    noise = RoadNoise(cfg)
    listing = card("4")
    listing.lat, listing.lng = 51.54, 0.0
    noise.annotate(listing)
    assert listing.nearest_road is None
