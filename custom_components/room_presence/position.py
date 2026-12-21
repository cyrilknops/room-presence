"""Position of a beacon on a floor plan, from the signal of every Bluetooth proxy.

No Home Assistant imports: pure Python and numpy, so the tests can run it directly.

The floor plan comes from the service ``room_presence.set_map`` (for example sent by a dashboard):
per floor the scale (drawing units per metre), the rooms (an area id and a polygon) and the
proxies (MAC address and a point). All coordinates are in drawing units.

Model: distance in m = 10 ^ ((ref - dBm) / (10 * n)). The reference ``ref`` (the signal at 1 m)
differs per phone and per pocket, so the fit finds it for every grid point: only the differences
between the proxies count. A proxy that is online but does not hear the beacon is probably
farther away than the distance of a ``silent_dbm`` signal.

One cost calculation over a grid of points inside the rooms gives three results:
- ``room``: the best point inside the current room (the room of the room engine),
- ``soft``: the best point anywhere, with an extra cost for a point outside the current room,
- ``free``: the best point anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from typing import Any

import numpy as np

MODES = ("room", "soft", "free")
MAX_POINTS = 60000  # grid points per floor; the step grows on a very large plan


@dataclass
class PositionSettings:
    n: float = 2.6  # path loss exponent
    ref_min: float = -75.0  # dBm at 1 m, lowest and highest value the fit may use
    ref_max: float = -50.0
    step_m: float = 0.16  # grid step in m
    silent_dbm: float = -92.0  # a proxy that does not hear the beacon is farther than this signal
    silent_weight: float = 0.25
    soft_cost: float = 0.6  # extra cost for a point outside the current room (mode soft)
    smooth: float = 0.5  # part of the way to a new point per update (1 = no smoothing)
    r_min_m: float = 0.5  # circle of uncertainty
    r_max_m: float = 4.0
    min_proxies: int = 2  # proxies on the floor that must hear the beacon
    dwell: float = 5.0  # s a new room (not the room of the engine) must be the best before the free or soft room changes
    keep: float = 10.0  # s the last position stays when there is no new one


@dataclass
class Fix:
    """One position on a floor, in drawing units."""

    x: float
    y: float
    r: float
    area: str | None
    proxies: int


def point_in_poly(x: float, y: float, pts: list[tuple[float, float]]) -> bool:
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


class FloorGrid:
    """The search grid of one floor, with the log distance from every point to every proxy."""

    def __init__(self, per_meter: float, rooms: list[tuple[str, list[tuple[float, float]]]],
                 proxies: list[tuple[str, float, float]], step_m: float) -> None:
        self.per_meter = float(per_meter)
        self.rooms = rooms
        self.macs = [m for m, _, _ in proxies]
        self.proxy_xy = np.array([[x, y] for _, x, y in proxies], dtype=float).reshape(-1, 2)
        xs = [p[0] for _, pts in rooms for p in pts]
        ys = [p[1] for _, pts in rooms for p in pts]
        points: list[tuple[float, float, int]] = []
        self.areas: list[str] = []
        if xs:
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            step = max(step_m * self.per_meter, 1e-6)
            while ((x1 - x0) / step + 1) * ((y1 - y0) / step + 1) > MAX_POINTS:
                step *= 1.25
            self.step = step
            area_index: dict[str, int] = {}
            y = y0 + step / 2
            while y < y1:
                x = x0 + step / 2
                while x < x1:
                    for area, pts in rooms:
                        if point_in_poly(x, y, pts):
                            points.append((x, y, area_index.setdefault(area, len(area_index))))
                            break
                    x += step
                y += step
            self.areas = list(area_index)
        else:
            self.step = step_m * self.per_meter
        arr = np.array(points, dtype=float).reshape(-1, 3)
        self.x = arr[:, 0]
        self.y = arr[:, 1]
        self.area_idx = arr[:, 2].astype(int)
        # ln(distance in m) from every point to every proxy, at least 0.3 m
        if len(self.macs) and len(self.x):
            dx = self.x[:, None] - self.proxy_xy[None, :, 0]
            dy = self.y[:, None] - self.proxy_xy[None, :, 1]
            self.logd = np.log(np.maximum(0.3, np.hypot(dx, dy) / self.per_meter))
        else:
            self.logd = np.zeros((len(self.x), len(self.macs)))
        self.mac_index = {m: i for i, m in enumerate(self.macs)}

    @property
    def size(self) -> int:
        return len(self.x)

    def area_of(self, area: str | None) -> int:
        return self.areas.index(area) if area in self.areas else -1


def locate(grid: FloorGrid, scan: dict[str, float], online: set[str] | None, area: str | None,
           s: PositionSettings) -> dict[str, Fix]:
    """The best point per mode. Empty when too few proxies of this floor hear the beacon."""
    if not grid.size:
        return {}
    heard = [(grid.mac_index[m], v) for m, v in scan.items() if m in grid.mac_index]
    if len(heard) < max(2, s.min_proxies):
        return {}
    idx = np.array([i for i, _ in heard])
    dbm = np.array([v for _, v in heard], dtype=float)
    k = math.log(10) / (10 * s.n)
    kr = k * dbm
    w = np.clip((dbm + 95) / 30, 0.05, 1.0)  # weak signals vary more: they count less
    sw = w.sum()
    # u = ln(distance) + k * dBm should be the same (k * ref) for every proxy: the best ref is the weighted mean
    u = grid.logd[:, idx] + kr[None, :]
    kref = np.clip((u @ w) / sw, k * s.ref_min, k * s.ref_max)
    cost = ((u - kref[:, None]) ** 2) @ w
    heard_set = {grid.macs[i] for i in idx}
    silent = [grid.mac_index[m] for m in grid.macs if m not in heard_set and (online is None or m in online)]
    if silent:
        l_silent = kref - k * s.silent_dbm  # ln of the distance of a silent_dbm signal
        d = l_silent[:, None] - grid.logd[:, silent]
        cost = cost + s.silent_weight * np.where(d > 0, d * d, 0.0).sum(axis=1)
    ai = grid.area_of(area)
    in_room = grid.area_idx == ai
    out: dict[str, Fix] = {}
    temp = 0.15 * max(1.0, len(heard) / 3)
    for mode in MODES:
        if mode == "room":
            if ai < 0 or not in_room.any():
                continue
            c = np.where(in_room, cost, np.inf)
        elif mode == "soft" and ai >= 0:
            c = cost + np.where(in_room, 0.0, s.soft_cost)
        else:
            c = cost
        best = int(np.argmin(c))
        bx, by = grid.x[best], grid.y[best]
        # Uncertainty: the spread of the good points around the best one
        wt = np.exp(-(c - c[best]) / temp)
        wt[wt < 0.01] = 0.0
        r = math.sqrt(float((wt * ((grid.x - bx) ** 2 + (grid.y - by) ** 2)).sum() / max(wt.sum(), 1e-9)))
        r = min(s.r_max_m * grid.per_meter, max(s.r_min_m * grid.per_meter, r))
        out[mode] = Fix(float(bx), float(by), r, grid.areas[grid.area_idx[best]], len(heard))
    return out


@dataclass
class Position:
    """A smoothed position with the room that holds against noise."""

    x: float
    y: float
    r: float
    area: str | None
    floor: str
    proxies: int
    at: float


@dataclass
class PositionFilter:
    """Smoothing of the point and the hold of the room for one mode."""

    mode: str
    settings: PositionSettings
    last: Position | None = None
    _cand: str | None = None
    _cand_since: float = 0.0
    _seen: float = field(default=-1e9)

    def reset(self) -> None:
        self.last = None
        self._cand = None

    def update(self, now: float, fix: Fix | None, floor: str | None, room_area: str | None) -> Position | None:
        s = self.settings
        if fix is None or floor is None:
            if self.last is not None and floor == self.last.floor and now - self._seen <= s.keep:
                return self.last
            self.reset()
            return None
        self._seen = now
        prev = self.last
        if prev is not None and (prev.floor != floor or (self.mode == "room" and prev.area != room_area)):
            prev = None  # another floor (or another room in mode room): jump
        if prev is None:
            area = room_area if self.mode == "room" else fix.area
            self._cand = None
            self.last = Position(fix.x, fix.y, fix.r, area, floor, fix.proxies, now)
            return self.last
        g = s.smooth
        if self.mode == "room":
            area = room_area
        elif fix.area == prev.area:
            area, self._cand = prev.area, None
        elif fix.area == room_area:
            area, self._cand = fix.area, None  # the room engine agrees: no need to wait
        elif fix.area != self._cand:
            area, self._cand, self._cand_since = prev.area, fix.area, now
        elif now - self._cand_since >= s.dwell:
            area, self._cand = fix.area, None
        else:
            area = prev.area
        self.last = Position(
            prev.x + g * (fix.x - prev.x), prev.y + g * (fix.y - prev.y), prev.r + g * (fix.r - prev.r),
            area, floor, fix.proxies, now,
        )
        return self.last


def parse_points(value: Any) -> list[tuple[float, float]]:
    """Polygon points as [[x, y], ...] or the SVG text "x,y x,y ..."."""
    if isinstance(value, str):
        out = []
        for pair in value.replace(";", " ").split():
            a, b = pair.split(",")
            out.append((float(a), float(b)))
        return out
    return [(float(p[0]), float(p[1])) for p in value]


def normalise_map(data: dict[str, Any]) -> dict[str, Any]:
    """Check and clean the map of set_map. Raises ValueError with a clear text."""
    floors_in = data.get("floors") or {}
    if not isinstance(floors_in, dict):
        raise ValueError("floors must be a mapping of floor id to floor data")
    floors: dict[str, Any] = {}
    for fid, fl in floors_in.items():
        try:
            per_meter = float(fl["per_meter"])
        except (KeyError, TypeError, ValueError) as err:
            raise ValueError(f"floor {fid}: per_meter is missing or not a number") from err
        if not 0 < per_meter < 100000:
            raise ValueError(f"floor {fid}: per_meter must be more than 0")
        rooms = []
        for room in fl.get("rooms") or []:
            area = str(room.get("area") or "").strip()
            try:
                pts = parse_points(room.get("points") or [])
            except (TypeError, ValueError, IndexError) as err:
                raise ValueError(f"floor {fid}, room {area}: points are not valid") from err
            if not area or len(pts) < 3:
                raise ValueError(f"floor {fid}: every room needs an area and at least 3 points")
            rooms.append({"area": area, "points": [[round(x, 2), round(y, 2)] for x, y in pts]})
        proxies = []
        for p in fl.get("proxies") or []:
            mac = str(p.get("mac") or "").strip().upper()
            if len(mac) != 17 or mac.count(":") != 5:
                raise ValueError(f"floor {fid}: proxy MAC {mac!r} is not valid")
            proxies.append({"mac": mac, "x": round(float(p["x"]), 2), "y": round(float(p["y"]), 2)})
        floors[str(fid)] = {"per_meter": per_meter, "rooms": rooms, "proxies": proxies}
    version = str(data.get("version") or "").strip()
    if not version:
        version = hashlib.sha1(json.dumps(floors, sort_keys=True).encode()).hexdigest()[:10]
    return {"version": version, "floors": floors}


class FloorMap:
    """The saved floor plan, with a grid per floor (built when it is first needed)."""

    def __init__(self, data: dict[str, Any] | None = None, step_m: float = PositionSettings.step_m) -> None:
        self.step_m = step_m
        self.data: dict[str, Any] = {"version": None, "floors": {}}
        self._grids: dict[str, FloorGrid] = {}
        if data:
            self.set(data)

    @property
    def version(self) -> str | None:
        return self.data.get("version")

    def set(self, data: dict[str, Any]) -> None:
        self.data = normalise_map(data)
        self._grids = {}

    def grid(self, floor: str | None) -> FloorGrid | None:
        if not floor:
            return None
        fl = self.data["floors"].get(floor)
        if not fl or not fl["rooms"]:
            return None
        if floor not in self._grids:
            self._grids[floor] = FloorGrid(
                fl["per_meter"],
                [(r["area"], [tuple(p) for p in r["points"]]) for r in fl["rooms"]],
                [(p["mac"], p["x"], p["y"]) for p in fl["proxies"]],
                self.step_m,
            )
        return self._grids[floor]

    def summary(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "floors": {
                fid: {"rooms": len(fl["rooms"]), "proxies": len(fl["proxies"]), "per_meter": fl["per_meter"]}
                for fid, fl in self.data["floors"].items()
            },
        }
