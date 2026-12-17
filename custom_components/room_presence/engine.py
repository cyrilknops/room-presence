"""Room decision for one BLE beacon. Pure Python, no Home Assistant imports.

The engine gets RSSI samples per scanner and a context (phone still or moving,
motion per room, Wi-Fi floor). It returns the room the beacon is in now.

Rules:
- Per scanner: the median of the samples of the last `window` seconds.
- Per room: the strongest scanner in that room.
- A new room must be stronger than the current room by a margin, for a dwell time.
  The margin and dwell time are larger when the phone is still and smaller when it moves.
- Fresh motion in the new room makes the switch easier; motion only in the
  current room makes it harder.
- When the Wi-Fi access point says another floor, a switch to that other floor is harder.
- When no scanner in the current room hears the beacon for `lost_after` seconds,
  the strongest room wins at once.

Learned rooms (corrections from a person):
- A correction puts the beacon in a room at once and holds it there for `hold` seconds
  (or until the phone moves). It also saves the signal pattern (the value of every scanner).
- With saved patterns, the nearest patterns (k nearest neighbours) can name the room,
  also a room without a scanner. When they agree well enough, that room wins (after the dwell time),
  else the normal rules above decide.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from statistics import median

NO_SIGNAL = -120.0
FLOOR_DBM = -110.0


@dataclass
class Settings:
    window: float = 4.0  # s of samples per scanner
    stale: float = 10.0  # s after which a scanner reading is ignored
    fade_after: float = 1.5  # s without a new sample before a reading starts to fade
    fade_rate: float = 4.0  # dB per s
    margin: float = 5.0  # dB lead needed for a normal switch
    dwell: float = 2.0  # s the lead must hold
    still_margin: float = 10.0
    still_dwell: float = 12.0
    moving_margin: float = 3.0
    moving_dwell: float = 1.0
    motion_bonus: float = 4.0  # dB
    motion_window: float = 20.0  # s that motion counts as fresh
    floor_penalty: float = 6.0  # dB
    lost_after: float = 5.0  # s without any sample in the current room
    away_after: float = 90.0
    # Learned patterns
    learn_k: int = 5  # nearest patterns that vote
    learn_share: float = 0.6  # part of the votes a room needs
    learn_distance: float = 9.0  # dB (RMS over the scanners): a pattern further away does not count
    learn_missing: float = -100.0  # dBm for a scanner that does not hear the beacon
    learn_max: int = 40  # patterns kept per room (the oldest go first)
    hold: float = 300.0  # s a correction holds the room (unless the phone moves)
    position_dwell: float = 5.0  # s (floor plan positions): a new free or soft room must hold this long


@dataclass
class Context:
    """What else is known at this moment."""

    still: bool = False  # phone screen off and not moving
    moving: bool = False  # walking, or screen just turned on
    motion_on: set[str] = field(default_factory=set)  # areas with motion now
    motion_recent: set[str] = field(default_factory=set)  # areas with motion in the motion window
    wifi_floor: str | None = None


@dataclass
class Decision:
    area: str | None
    best: str | None
    lead: float | None  # dB of the current room over the next room (or of best over current)
    reason: str
    areas: dict[str, float]
    changed: bool
    learned: str | None = None  # room of the nearest learned patterns (when they agree)
    learned_share: float | None = None


class RoomEngine:
    def __init__(
        self,
        settings: Settings | None = None,
        scanner_area: dict[str, str] | None = None,
        area_floor: dict[str, str | None] | None = None,
        offsets: dict[str, float] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.scanner_area = scanner_area or {}
        self.area_floor = area_floor or {}
        self.offsets = offsets or {}
        self._samples: dict[str, deque[tuple[float, float]]] = {}
        self._gaps: dict[str, deque[float]] = {}  # time between samples per scanner
        self.area: str | None = None
        self.last_seen: float | None = None
        self._area_fresh: float | None = None  # last sample time in the current area
        self._cand: str | None = None
        self._cand_since = 0.0
        self.switched_at: float | None = None
        # Learned patterns: (area, {scanner: dBm}); scanners that are online now (None = all)
        self.patterns: list[tuple[str, dict[str, float]]] = []
        self.alive: set[str] | None = None
        self.hold_until: float | None = None
        self._hold_pattern: dict[str, float] | None = None
        self._learned_now: tuple[str | None, float | None] = (None, None)

    # ------------------------------------------------------------ samples
    def add_sample(self, scanner: str, rssi: float, ts: float) -> None:
        q = self._samples.setdefault(scanner, deque(maxlen=64))
        if q and ts <= q[-1][0]:
            return
        if q:
            self._gaps.setdefault(scanner, deque(maxlen=12)).append(ts - q[-1][0])
        q.append((ts, float(rssi)))
        self.last_seen = ts if self.last_seen is None else max(self.last_seen, ts)

    def gap(self, scanner: str) -> float:
        """Typical time between two samples of one scanner (slow phones and busy proxies report less)."""
        g = self._gaps.get(scanner)
        return median(g) if g and len(g) >= 3 else 1.0

    def scanner_values(self, now: float) -> dict[str, float]:
        s = self.settings
        out: dict[str, float] = {}
        for scanner, q in self._samples.items():
            while q and now - q[0][0] > max(s.window, s.stale, 4 * self.gap(scanner)):
                q.popleft()
            gap = self.gap(scanner)
            if not q or now - q[-1][0] > max(s.stale, 4 * gap):
                continue
            recent = [r for t, r in q if now - t <= max(s.window, 2 * gap)] or [q[-1][1]]
            # A scanner that stops hearing the beacon (you walked away) fades out
            fade = max(0.0, now - q[-1][0] - max(s.fade_after, 1.5 * gap)) * s.fade_rate
            value = median(recent) + self.offsets.get(scanner, 0.0) - fade
            if value >= FLOOR_DBM:  # faded below what a scanner can hear: no reading
                out[scanner] = value
        return out

    def _lost_after(self, area: str | None) -> float:
        gaps = [self.gap(sc) for sc, a in self.scanner_area.items() if a == area and sc in self._samples]
        return max(self.settings.lost_after, 3 * min(gaps)) if gaps else self.settings.lost_after

    def _last_sample(self, area: str | None) -> float | None:
        times = [q[-1][0] for sc, q in self._samples.items() if q and self.scanner_area.get(sc) == area]
        return max(times) if times else None

    def area_values(self, now: float) -> dict[str, float]:
        areas: dict[str, float] = {}
        for scanner, value in self.scanner_values(now).items():
            area = self.scanner_area.get(scanner)
            if not area:
                continue
            if value > areas.get(area, NO_SIGNAL):
                areas[area] = value
        return areas

    # ------------------------------------------------------------ learned patterns
    def distance(self, a: dict[str, float], b: dict[str, float]) -> float | None:
        """RMS difference in dB over the scanners that hear one of the two (and are online)."""
        miss = self.settings.learn_missing
        keys = {k for k in (a.keys() | b.keys()) if self.alive is None or k in self.alive}
        if not keys:
            return None
        total = sum((max(a.get(k, miss), miss) - max(b.get(k, miss), miss)) ** 2 for k in keys)
        return (total / len(keys)) ** 0.5

    def classify(self, values: dict[str, float]) -> tuple[str | None, float, int]:
        """Room of the nearest learned patterns: (area, share of the votes, votes)."""
        s = self.settings
        if not values or not self.patterns:
            return None, 0.0, 0
        near: list[tuple[float, str]] = []
        for area, pattern in self.patterns:
            d = self.distance(values, pattern)
            if d is not None and d <= s.learn_distance:
                near.append((d, area))
        if not near:
            return None, 0.0, 0
        near.sort()
        votes: dict[str, float] = {}
        for d, area in near[: max(1, int(s.learn_k))]:
            votes[area] = votes.get(area, 0.0) + 1.0 / (1.0 + d)
        area = max(votes, key=votes.get)
        return area, votes[area] / sum(votes.values()), len(near[: max(1, int(s.learn_k))])

    def learn(self, area: str, values: dict[str, float]) -> bool:
        """Save one pattern for a room. False when there is nothing to save."""
        if not area or not values:
            return False
        self.patterns.append((area, dict(values)))
        same = [i for i, (a, _) in enumerate(self.patterns) if a == area]
        for i in reversed(same[: max(0, len(same) - int(self.settings.learn_max))]):
            del self.patterns[i]
        return True

    def forget(self, area: str | None = None) -> int:
        before = len(self.patterns)
        self.patterns = [p for p in self.patterns if area and p[0] != area]
        return before - len(self.patterns)

    def correct(self, area: str, now: float, hold: float | None = None, values: dict[str, float] | None = None) -> None:
        """A person says where the beacon is: switch at once and hold the room.

        The hold ends after `hold` seconds, when the phone moves, or when the signal is far
        from the pattern at the correction (the person walked away).
        """
        self._switch(area, now)
        self.hold_until = now + (self.settings.hold if hold is None else hold)
        self._hold_pattern = dict(values) if values else None

    def pattern_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for area, _ in self.patterns:
            out[area] = out.get(area, 0) + 1
        return out

    def _has_scanner(self, area: str | None) -> bool:
        return area is not None and area in self.scanner_area.values()

    # ------------------------------------------------------------ decision
    def _need(self, best: str, ctx: Context) -> tuple[float, float]:
        s = self.settings
        if ctx.moving:
            margin, dwell = s.moving_margin, s.moving_dwell
        elif ctx.still:
            margin, dwell = s.still_margin, s.still_dwell
        else:
            margin, dwell = s.margin, s.dwell
        if best in ctx.motion_recent:
            margin -= s.motion_bonus
            dwell = min(dwell, s.moving_dwell)
        if self.area in ctx.motion_on and best not in ctx.motion_recent:
            margin += s.motion_bonus
        if ctx.wifi_floor:
            fb = self.area_floor.get(best)
            fc = self.area_floor.get(self.area) if self.area else None
            if fb and fb != ctx.wifi_floor and fc == ctx.wifi_floor:
                margin += s.floor_penalty
        return max(margin, 0.0), max(dwell, 0.0)

    def _switch(self, area: str | None, now: float) -> None:
        self.area = area
        self._cand = None
        self.switched_at = now
        self._area_fresh = self._last_sample(area) if area else None

    def evaluate(self, now: float, ctx: Context | None = None) -> Decision:
        ctx = ctx or Context()
        d = self._evaluate(now, ctx)
        if d.learned is None and self.patterns:
            d.learned, d.learned_share = self._learned_now
        return d

    def _candidate(self, new: str, now: float, dwell: float, reason: str, areas: dict[str, float],
                   best: str | None) -> Decision:
        """Switch to `new` when it stays the candidate for `dwell` seconds."""
        if self._cand != new:
            self._cand = new
            self._cand_since = now
        if now - self._cand_since >= dwell:
            self._switch(new, now)
            return Decision(new, best, None, reason, areas, True)
        return Decision(self.area, best, None, f"wait {dwell - (now - self._cand_since):.1f} s", areas, False)

    def _evaluate(self, now: float, ctx: Context) -> Decision:
        s = self.settings
        areas = self.area_values(now)
        best = max(areas, key=areas.get) if areas else None
        before = self.area
        self._learned_now = (None, None)

        if not areas:
            if self.area and self.last_seen is not None and now - self.last_seen > s.away_after:
                self._switch(None, now)
                self.hold_until = None
                return Decision(None, None, None, "away", areas, before is not None)
            return Decision(self.area, None, None, "no signal", areas, False)

        # A correction holds the room for a while; the phone moving ends the hold
        if self.hold_until is not None:
            far = False
            if self._hold_pattern:
                dist = self.distance(self.scanner_values(now), self._hold_pattern)
                far = dist is not None and dist > 1.5 * s.learn_distance
            if ctx.moving or now >= self.hold_until or far:
                self.hold_until = None
            else:
                return Decision(self.area, best, None, "correction", areas, False)

        # Learned patterns first: they also know rooms without a scanner
        learned, share, _ = self.classify(self.scanner_values(now))
        if learned is not None:
            self._learned_now = (learned, round(share, 2))
        if learned is not None and share >= s.learn_share:
            if self.area is None:
                self._switch(learned, now)
                return Decision(learned, best, None, "first (learned)", areas, True, learned, share)
            if learned == self.area:
                self._cand = None
                return Decision(self.area, best, None, "learned", areas, False, learned, share)
            _margin, dwell = self._need(learned, ctx)
            d = self._candidate(learned, now, dwell, "learned", areas, best)
            d.learned, d.learned_share = learned, share
            return d

        # In a room without a scanner (from a correction or a pattern) that the patterns do not confirm now:
        # the strongest room takes over after the dwell time
        if self.area is not None and not self._has_scanner(self.area):
            _margin, dwell = self._need(best, ctx)
            return self._candidate(best, now, dwell, "learned room left", areas, best)

        if self.area is None:
            self._switch(best, now)
            return Decision(best, best, None, "first", areas, True)

        cur = areas.get(self.area)
        last = self._last_sample(self.area)
        if last is not None:
            self._area_fresh = last
        if self._area_fresh is None or now - self._area_fresh >= self._lost_after(self.area):
            # No scanner in the current room hears the beacon any more: the strongest other room wins
            others = {a: v for a, v in areas.items() if a != self.area}
            if others:
                new = max(others, key=others.get)
                self._switch(new, now)
                return Decision(new, best, None, "current room lost", areas, True)
            return Decision(self.area, best, None, "current room quiet", areas, False)
        if best == self.area:
            self._cand = None
            others = [v for a, v in areas.items() if a != best]
            lead = areas[best] - max(others) if others else None
            return Decision(self.area, best, lead, "stay", areas, False)
        if cur is None:
            return Decision(self.area, best, None, "current room quiet", areas, False)

        lead = areas[best] - cur
        margin, dwell = self._need(best, ctx)
        if lead < margin:
            self._cand = None
            return Decision(self.area, best, lead, f"lead {lead:.1f} < {margin:.1f} dB", areas, False)
        if self._cand != best:
            self._cand = best
            self._cand_since = now
        if now - self._cand_since >= dwell:
            reason = "motion" if best in ctx.motion_recent else "moving" if ctx.moving else "stronger"
            self._switch(best, now)
            return Decision(best, best, lead, reason, areas, True)
        return Decision(self.area, best, lead, f"wait {dwell - (now - self._cand_since):.1f} s", areas, False)
