"""Tiny GeoJSON point-in-polygon (even-odd ray casting). No shapely dependency:
isochrone containment is the only geometry this tool needs.
"""

from __future__ import annotations


def _in_ring(lng: float, lat: float, ring: list[list[float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat):
            x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lng < x_cross:
                inside = not inside
        j = i
    return inside


def _in_polygon(lng: float, lat: float, rings: list) -> bool:
    if not rings or not _in_ring(lng, lat, rings[0]):
        return False
    return not any(_in_ring(lng, lat, hole) for hole in rings[1:])


def point_in_geojson(lat: float, lng: float, geometry: dict) -> bool:
    """geometry: a GeoJSON Geometry, Feature, or FeatureCollection (coords are [lng, lat])."""
    gtype = geometry.get("type")
    if gtype == "FeatureCollection":
        return any(point_in_geojson(lat, lng, f) for f in geometry.get("features", []))
    if gtype == "Feature":
        return point_in_geojson(lat, lng, geometry.get("geometry") or {})
    if gtype == "Polygon":
        return _in_polygon(lng, lat, geometry.get("coordinates") or [])
    if gtype == "MultiPolygon":
        return any(_in_polygon(lng, lat, poly) for poly in geometry.get("coordinates") or [])
    if gtype == "GeometryCollection":
        return any(point_in_geojson(lat, lng, g) for g in geometry.get("geometries", []))
    return False
