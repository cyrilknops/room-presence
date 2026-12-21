# Room Presence

Fast and stable room tracking for one BLE beacon (for example the iBeacon of the Home Assistant companion app), with the Bluetooth proxies that you already have.

## How it works

- Every second, it reads the beacon from **all** Bluetooth scanners (ESPHome proxies, Shelly, local adapters).
- The room of a scanner is the area of its device in Home Assistant.
- Per scanner: the median of the last 4 s. A scanner that stops hearing the beacon fades out (4 dB/s after 1.5 s).
- Per room: the strongest scanner in that room.
- A new room must be stronger than the current room by a **margin** for a **dwell time**:

| Situation | Margin | Time |
|---|---|---|
| Normal | 5 dB | 2 s |
| Phone still (screen off, not walking) | 10 dB | 12 s |
| Walking, or screen just turned on | 3 dB | 1 s |
| Fresh motion in the new room | −4 dB, at most 1 s | |
| Motion only in the current room | +4 dB | |
| Wi-Fi access point on the other floor | +6 dB | |

- When no scanner in the current room hears the beacon for 5 s, the strongest other room wins.
- After 90 s without any signal the room is unknown.

## Entities

- `sensor.<name>_room`: the room (area name). Attributes: `area_id`, `floor_id`, `lead_db`, `reason`, `areas` (dB per room), `scanners` (dBm per scanner MAC now, with the offsets; for a position on a floor plan), `context`. The changing attributes are not saved in the history database.
- `sensor.<name>_strongest_room` (diagnostic): the strongest room at this moment, without hold. Use it to compare.
- `sensor.<name>_soft_room` and `sensor.<name>_free_room`: the room of the position on a floor plan (see below). Without a floor plan they are the same as the room.

## Corrections and learned rooms

When the room is wrong, tell the tracker the right room:

```yaml
action: room_presence.set_room
target:
  entity_id: sensor.cyril_room
data:
  room: living_room   # area id
  learn: true         # default: save the signal pattern
  hold: 300           # default: seconds to keep this room
```

- The room changes at once. It stays until the hold time ends, the phone moves, or the signal is far from the signal at the correction.
- With `learn`, the value of every Bluetooth proxy is saved as a pattern for that room (one now, and more in the next 30 s while the phone stays there). Up to 40 patterns per room are kept.
- Later the nearest patterns (k nearest neighbours) name the room when they agree. This also finds rooms without a Bluetooth proxy of their own. When no pattern is near, the normal strongest-room rules decide.
- `room_presence.forget_patterns` removes the patterns (all, or of one `room`).
- The room sensor shows `learned_area`, `learned_share`, `patterns` (per room) and `last_correction`.

## Floor plan positions

When you send a floor plan, every tracker also gets a position on it, and two more rooms:

- **Free room**: the room of the best point anywhere on the floor.
- **Soft room**: the same, but a point outside the room of `sensor.<name>_room` costs a bit more, so it changes room less easily.

The plan has, per floor id of Home Assistant, the scale, the rooms and the places of the Bluetooth proxies, all in the units of your drawing:

```yaml
action: room_presence.set_map
data:
  version: "2026-12-17"     # optional; shown as map_version on the sensors
  floors:
    main_floor:
      per_meter: 62         # drawing units per metre
      rooms:
        - area: kitchen
          points: "403,129 651,129 651,330 403,330"   # or [[403, 129], [651, 129], ...]
      proxies:
        - mac: "AA:BB:CC:DD:EE:01"    # the Bluetooth source of the proxy
          x: 450
          y: 200
```

- The plan is saved and used by all trackers. Send `floors: {}` to remove it.
- The position is found on the floor of the room, when at least 2 proxies of that floor hear the beacon. The distance model is `10 ^ ((ref - dBm) / (10 * 2.6))` m, with the 1 m reference `ref` fitted per point (between -75 and -50 dBm), so only the differences between the proxies count. A proxy that is online but does not hear the beacon counts as far away.
- A new free or soft room must be the best for **Floor plan room hold** (option, default 5 s), unless it is also the room of `sensor.<name>_room`. The point itself moves every second, with smoothing.
- Attributes: `area_id`, `floor_id`, `positioned` (false: no position, the state is the room), `x`, `y`, `r` (uncertainty, drawing units), `r_m`, `proxies`, `map_version`. The room sensor has `position` with the point inside its own room. The position attributes are not saved in the history database.

## Setup

1. Companion app: Settings → Companion app → Manage sensors → **BLE transmitter**: on.
   For fast tracking set *Advertise mode* to **Low latency** and *Transmit power* to **High** (uses more battery).
2. Optional sensors in the companion app: **Interactive**, **Detected activity**, **Wi-Fi BSSID**.
3. Give every Bluetooth proxy device an area.
4. Settings → Devices & services → Add integration → **Room Presence**. Pick the phone.

All margins and times can be changed in the options.

### Wi-Fi floor

With the phone's **Wi-Fi BSSID** sensor, the integration knows the floor of the access point you are on: give each access point device (for example from the UniFi integration) an area on a floor. A BSSID is matched to the access point with the same MAC address except the last byte. If that does not work for your access points, the options take a manual list: one `BSSID = floor_id` per line.
