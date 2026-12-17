"""Floor plan positions: grid, fit, soft and free room, smoothing and hold."""

import pytest

from custom_components.room_presence.position import (
    Fix,
    FloorMap,
    PositionFilter,
    PositionSettings,
    locate,
    normalise_map,
)

A, B, C = "AA:00:00:00:00:01", "AA:00:00:00:00:02", "AA:00:00:00:00:03"
# Two rooms of 6.5 x 3.2 m side by side (62 drawing units per metre), a proxy in the middle of each,
# and a third proxy at the far end of the kitchen
PLAN = {
    "floors": {
        "main": {
            "per_meter": 62,
            "rooms": [
                {"area": "living", "points": "0,0 400,0 400,200 0,200"},
                {"area": "kitchen", "points": [[400, 0], [800, 0], [800, 200], [400, 200]]},
            ],
            "proxies": [{"mac": A, "x": 100, "y": 100}, {"mac": B, "x": 700, "y": 100}, {"mac": C.lower(), "x": 790, "y": 10}],
        }
    }
}
S = PositionSettings()


def grid():
    return FloorMap(PLAN).grid("main")


def test_grid_covers_only_the_rooms():
    g = grid()
    assert g.size > 1000
    assert set(g.areas) == {"living", "kitchen"}
    assert g.x.min() > 0 and g.x.max() < 800 and g.y.max() < 200
    assert g.macs[2] == C  # MACs are upper case


def test_strong_proxy_puts_the_point_near_it():
    out = locate(grid(), {A: -55, B: -85}, {A, B}, "living", S)
    assert out["free"].area == "living"
    assert out["free"].x < 300
    assert out["free"].proxies == 2


def test_soft_holds_the_room_where_free_does_not():
    # Slightly stronger in the kitchen: free goes there, soft stays in the room of the engine
    found = None
    for b in range(-70, -60):
        out = locate(grid(), {A: -66, B: b}, {A, B}, "living", S)
        if out["free"].area == "kitchen" and out["soft"].area == "living":
            found = b
            break
    assert found is not None
    out = locate(grid(), {A: -66, B: found}, {A, B}, "living", S)
    assert out["room"].area == "living" and out["room"].x < 400


def test_room_mode_stays_in_the_room():
    out = locate(grid(), {A: -85, B: -55}, {A, B}, "living", S)
    assert out["free"].area == "kitchen"
    assert out["room"].area == "living"


def test_silent_proxy_pushes_the_point_away():
    near_c = locate(grid(), {A: -75, B: -62}, {A, B}, "kitchen", S)["free"]
    silent_c = locate(grid(), {A: -75, B: -62}, {A, B, C}, "kitchen", S)["free"]
    dist = lambda f: ((f.x - 790) ** 2 + (f.y - 10) ** 2) ** 0.5  # noqa: E731
    assert dist(silent_c) >= dist(near_c)


def test_too_few_proxies_or_unknown_floor():
    assert locate(grid(), {A: -60}, {A, B}, "living", S) == {}
    assert locate(grid(), {"FF:00:00:00:00:00": -60, A: -70}, None, "living", S) == {}
    assert FloorMap(PLAN).grid("upstairs") is None
    # Room not on the plan: no in-room point, but soft and free work
    out = locate(grid(), {A: -60, B: -80}, None, "hall", S)
    assert "room" not in out and out["free"].area == "living"


def test_filter_holds_a_new_room_for_the_dwell():
    f = PositionFilter("free", PositionSettings(dwell=5))
    assert f.update(0, Fix(100, 100, 30, "living", 2), "main", "living").area == "living"
    for t in range(1, 5):
        assert f.update(t, Fix(500, 100, 30, "kitchen", 2), "main", "living").area == "living"
    assert f.update(5.9, Fix(500, 100, 30, "kitchen", 2), "main", "living").area == "living"  # first seen at 1 s
    assert f.update(6.1, Fix(500, 100, 30, "kitchen", 2), "main", "living").area == "kitchen"
    # Smoothing: half of the way per update
    g = PositionFilter("free", PositionSettings(smooth=0.5))
    g.update(0, Fix(100, 100, 30, "living", 2), "main", "living")
    assert g.update(1, Fix(300, 100, 30, "living", 2), "main", "living").x == 200


def test_filter_follows_the_engine_room_at_once():
    f = PositionFilter("free", PositionSettings(dwell=5))
    f.update(0, Fix(100, 100, 30, "living", 2), "main", "living")
    # The new room is also the room of the engine: no hold
    assert f.update(1, Fix(500, 100, 30, "kitchen", 2), "main", "kitchen").area == "kitchen"


def test_filter_jumps_on_another_floor_and_keeps_a_short_gap():
    f = PositionFilter("free", PositionSettings(keep=10))
    f.update(0, Fix(100, 100, 30, "living", 2), "main", "living")
    assert f.update(5, None, "main", "living").x == 100  # no new fix: keep the last one for a while
    assert f.update(20, None, "main", "living") is None
    f.update(21, Fix(100, 100, 30, "living", 2), "main", "living")
    p = f.update(22, Fix(600, 100, 30, "bedroom", 2), "up", "bedroom")
    assert (p.x, p.area, p.floor) == (600, "bedroom", "up")


def test_room_mode_jumps_with_the_engine_room():
    f = PositionFilter("room", PositionSettings())
    f.update(0, Fix(100, 100, 30, "living", 2), "main", "living")
    p = f.update(1, Fix(600, 100, 30, "kitchen", 2), "main", "kitchen")
    assert (p.x, p.area) == (600, "kitchen")


def test_normalise_map():
    m = normalise_map(PLAN)
    assert len(m["version"]) == 10
    assert m["floors"]["main"]["rooms"][0]["points"][1] == [400.0, 0.0]
    assert normalise_map({**PLAN, "version": "abc"})["version"] == "abc"
    assert normalise_map({"floors": {}})["floors"] == {}
    with pytest.raises(ValueError, match="MAC"):
        normalise_map({"floors": {"f": {"per_meter": 10, "rooms": [], "proxies": [{"mac": "nope", "x": 1, "y": 1}]}}})
    with pytest.raises(ValueError, match="3 points"):
        normalise_map({"floors": {"f": {"per_meter": 10, "rooms": [{"area": "a", "points": "0,0 1,1"}]}}})
    with pytest.raises(ValueError, match="per_meter"):
        normalise_map({"floors": {"f": {"rooms": []}}})
