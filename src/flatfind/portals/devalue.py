"""Decoder for devalue-style flattened JSON (as used by Rightmove's __PAGE_MODEL).

The payload is an array; objects map keys to integer indices into the same array,
plain arrays are lists of indices, and special values use tagged forms like
["Date", "2026-..."]. Negative indices encode undefined/NaN/etc.
"""

from __future__ import annotations

from typing import Any

_TAGS = {"Date", "Set", "Map", "BigInt", "RegExp", "Object", "null"}


def decode(arr: list, root: int = 0) -> Any:
    memo: dict[int, Any] = {}

    def resolve(i: Any) -> Any:
        if not isinstance(i, int):
            return i
        if i < 0:
            return None  # undefined / NaN / ±Infinity — none matter for listings
        if i in memo:
            return memo[i]
        v = arr[i]
        if isinstance(v, dict):
            out: dict = {}
            memo[i] = out
            for k, idx in v.items():
                out[k] = resolve(idx)
            return out
        if isinstance(v, list):
            if all(isinstance(x, int) for x in v):
                out_list: list = []
                memo[i] = out_list
                out_list.extend(resolve(x) for x in v)
                return out_list
            if v and isinstance(v[0], str) and v[0] in _TAGS:
                return resolve(v[1]) if len(v) > 1 else None
            memo[i] = v
            return v
        memo[i] = v
        return v

    return resolve(root)
