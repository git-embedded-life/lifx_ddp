# lifx_ddp

A Python `asyncio` service for Linux that proxies [DDP (Distributed Display Protocol)](https://www.3waylabs.com/ddp/) UDP streams from **xLights** to multiple **LIFX** lights over your local network using [`aiolifx`](https://pypi.org/project/aiolifx/).

```text
xLights  --[DDP / UDP 4048]-->  lifx_ddp_proxy.py  --[LIFX LAN / UDP 56700]-->  LIFX bulbs & strips
```

## Features

- **3WayLabs DDP v1 compliant**:
  - 10-byte standard header and 14-byte header with optional `T` (timecode) flag
  - Multi-packet frame reassembly via `offset` + `P` (push) flag (with optional timeout fallback)
  - Sequence number duplicate filtering (`seq` 1–15)
  - `Q` (query) replies for JSON Status (ID `251`) and JSON Config (ID `250`)
  - Supports **RGB** (8-bit), **RGBW** (8-bit), **HSL** (8-bit), and **Grayscale** (8-bit)
  - Supports destination ID filtering (`ddp_id`) and broadcast ID `255`
- **Multiple LIFX lights via `aiolifx`**:
  - Direct unicast connections (`ip` + `mac`) for reliability across subnets/VLANs
  - Optional LAN auto-discovery (both runtime and `--discover` config generator CLI)
  - Single-zone bulbs (`set_color`) and multizone strips/beams (`MultiZoneSetExtendedColorZones` chunked cleanly at 82 zones with legacy `set_color_zones` fallback)
  - Pure-white optimization (sets `saturation = 0` when `R == G == B` so LIFX uses its white LEDs at your configured Kelvin)
  - Per-light rate limiting (`max_fps`), latest-frame coalescing, change detection, optional keepalive, and idle blackout/power-off
- **Linux service ready**:
  - Clean `SIGTERM` / `SIGINT` shutdown
  - Structured stdout logging for `journald`
  - Includes a hardened `systemd` unit file ([lifx-ddp.service](lifx-ddp.service))

## Requirements

- Linux host on the same LAN as your LIFX lights (or able to route UDP `56700`)
- Python 3.10+
- `aiolifx` (see [requirements.txt](requirements.txt))

## Quick Setup (Linux)

```bash
sudo mkdir -p /opt/lifx-ddp /etc/lifx-ddp
sudo cp lifx_ddp_proxy.py requirements.txt /opt/lifx-ddp/
sudo cp config.example.json /etc/lifx-ddp/config.json

sudo pip3 install -r /opt/lifx-ddp/requirements.txt
```

### 1. Discover Your LIFX Lights

Run the built-in discovery helper to generate a complete initial config JSON (progress logs go to `stderr`, JSON goes to `stdout`) with each light's label, MAC, IP, mode, zone count, and sequential 1-based `start_channel`s:

```bash
python3 /opt/lifx-ddp/lifx_ddp_proxy.py --discover | sudo tee /etc/lifx-ddp/config.json > /dev/null
```

To avoid overwriting an existing config if no lights are found:

```bash
python3 /opt/lifx-ddp/lifx_ddp_proxy.py --discover > /tmp/lifx-config.json && sudo mv /tmp/lifx-config.json /etc/lifx-ddp/config.json
```

Then edit `/etc/lifx-ddp/config.json` as needed to adjust `start_channel`, `zones`, or `name` to match your xLights layout.

### 2. Configuration Notes

- `start_channel` is **1-based** to match xLights UI:
  - A single-zone RGB bulb uses **3 channels** (e.g. `1` → channels 1–3, next light starts at `4`).
  - A 16-zone RGB strip uses **48 channels** (`16 * 3`, e.g. `7` → channels 7–54).
- If you omit `ip` for a light, the proxy automatically starts `LifxDiscovery` to find it by `mac`.
- Set `discovery.enabled: true` if you want unknown lights on the LAN to be discovered and mapped automatically at runtime.
- `output.max_fps` defaults to `20` because LIFX Wi-Fi bulbs generally perform best at 10–25 Hz. Set `output.duration_ms` (e.g. `40`–`50`) for smooth interpolation between frames.
- `output.gamma` defaults to `1.0` (recommended if xLights handles gamma; use `2.2` if you want the proxy to apply gamma).
- `output.power_refresh_seconds` defaults to `15` — while DDP frames are actively streaming, the proxy polls `get_power()` periodically so bulbs that were turned off externally or rebooted are automatically powered back on and restored to their last color (`0` disables polling). Power is also re-asserted on black→non-black transitions, and closed UDP transports are automatically reconnected.

### 3. Configure xLights

1. Go to **Controllers** → **Add Ethernet**.
2. Set **Protocol** to `DDP`.
3. Set **IP Address** to the Linux host running this service.
4. Enable **Auto Size** (supported — the proxy dynamically buffers whatever channel count xLights sends), or manually set **Channels** to match the total channels used by your lights (e.g. `54` for the example config).
5. **Uncheck `Keep Channel Numbers`** so xLights sends DDP packets starting at offset `0` (matching `start_channel: 1, 4, 7, ...` in `config.json`). If you leave `Keep Channel Numbers` checked, xLights sends absolute show channel numbers and you must use those exact channel numbers as `start_channel` in `config.json`.
6. In **Layout**, assign your models to the matching controller start channels (matching `start_channel` in `config.json`), with **String Type** set to `RGB Nodes`.
   - If you assign a model by selecting the controller name instead of a manual start channel, set **Controller Connection → Protocol** to `WS2811` (it is only metadata for xLights' Visualizer / Upload Output and is not sent over DDP). Leave ports sequential or chained on Port `1`, and double-check each model's computed start channel matches `config.json`.
   - Note: **Upload Output** (pushing controller/port config from xLights to the device) is not supported.

### 4. Run as a `systemd` Service

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin lifx-ddp
sudo chown -R lifx-ddp:lifx-ddp /opt/lifx-ddp /etc/lifx-ddp

sudo cp lifx-ddp.service /etc/systemd/system/lifx-ddp.service
sudo systemctl daemon-reload
sudo systemctl enable --now lifx-ddp

# Check status and live logs
sudo systemctl status lifx-ddp
sudo journalctl -u lifx-ddp -f
```

If you have a firewall enabled (e.g. `ufw`), allow incoming DDP traffic:

```bash
sudo ufw allow 4048/udp comment "xLights DDP"
```

## Testing Locally

Run the unit tests (no LIFX hardware or `aiolifx` required):

```bash
python3 -m unittest test_lifx_ddp_proxy.py -v
```
