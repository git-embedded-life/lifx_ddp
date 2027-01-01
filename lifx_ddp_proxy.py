#!/usr/bin/env python3
"""DDP (Distributed Display Protocol) to LIFX proxy service.

Listens for DDP UDP frames (default port 4048, per https://www.3waylabs.com/ddp/)
from xLights or any other DDP sender and forwards color updates to one or more
LIFX lights on the local network using aiolifx (https://pypi.org/project/aiolifx/).
"""

from __future__ import annotations

import argparse
import asyncio
import colorsys
import contextlib
from dataclasses import dataclass, field
import inspect
import json
import logging
import os
import signal
import socket
import struct
import sys
import time
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# DDP Protocol Constants (https://www.3waylabs.com/ddp/)
# ---------------------------------------------------------------------------

DDP_PORT = 4048
DDP_HEADER_LEN = 10
DDP_TIMECODE_HEADER_LEN = 14
DDP_HEADER_STRUCT = struct.Struct(">BBBBIH")
DDP_TIMECODE_STRUCT = struct.Struct(">I")

# Byte 0: Flags (V V x T S R Q P)
DDP_FLAGS1_VER_MASK = 0xC0
DDP_FLAGS1_VER1 = 0x40
DDP_FLAGS1_TIMECODE = 0x10
DDP_FLAGS1_STORAGE = 0x08
DDP_FLAGS1_REPLY = 0x04
DDP_FLAGS1_QUERY = 0x02
DDP_FLAGS1_PUSH = 0x01

# Byte 1: Sequence number (lower 4 bits: 1..15, 0 = unused)
DDP_SEQ_MASK = 0x0F

# Byte 2: Data Type (C R TTT SSS)
DDP_TYPE_CUSTOMER = 0x80
DDP_TYPE_MASK = 0x38
DDP_TYPE_UNDEFINED = 0x00
DDP_TYPE_RGB = 0x08
DDP_TYPE_HSL = 0x10
DDP_TYPE_RGBW = 0x18
DDP_TYPE_GRAY = 0x20

DDP_SIZE_MASK = 0x07
DDP_SIZE_UNDEFINED = 0x00
DDP_SIZE_8BIT = 0x03

# Byte 3: Destination / Source ID
DDP_ID_DISPLAY = 1
DDP_ID_CONTROL = 246
DDP_ID_CONFIG = 250
DDP_ID_STATUS = 251
DDP_ID_ALL = 255

# LIFX constants
LIFX_MAX_EXTENDED_ZONES = 82
LIFX_DEFAULT_KELVIN = 3500
LIFX_MIN_KELVIN = 1500
LIFX_MAX_KELVIN = 9000

PROXY_VERSION = "1.0.0"

LOG = logging.getLogger("lifx_ddp")

HSBK = tuple[int, int, int, int]


# ---------------------------------------------------------------------------
# DDP Packet Parsing & Encoding
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DDPPacket:
    """Parsed DDP packet."""

    flags1: int
    sequence: int
    data_type: int
    dest_id: int
    offset: int
    length: int
    timecode: Optional[int]
    payload: bytes

    @property
    def version(self) -> int:
        return (self.flags1 & DDP_FLAGS1_VER_MASK) >> 6

    @property
    def has_timecode(self) -> bool:
        return bool(self.flags1 & DDP_FLAGS1_TIMECODE)

    @property
    def is_storage(self) -> bool:
        return bool(self.flags1 & DDP_FLAGS1_STORAGE)

    @property
    def is_reply(self) -> bool:
        return bool(self.flags1 & DDP_FLAGS1_REPLY)

    @property
    def is_query(self) -> bool:
        return bool(self.flags1 & DDP_FLAGS1_QUERY)

    @property
    def is_push(self) -> bool:
        return bool(self.flags1 & DDP_FLAGS1_PUSH)

    @property
    def pixel_format(self) -> str:
        """Return canonical pixel format name: rgb, rgbw, hsl, or gray."""
        if self.data_type == 0 or (self.data_type & DDP_TYPE_CUSTOMER):
            return "rgb"
        ttt = self.data_type & DDP_TYPE_MASK
        sss = self.data_type & DDP_SIZE_MASK
        if sss not in (DDP_SIZE_UNDEFINED, DDP_SIZE_8BIT):
            return "rgb"
        if ttt == DDP_TYPE_RGBW:
            return "rgbw"
        if ttt == DDP_TYPE_HSL:
            return "hsl"
        if ttt == DDP_TYPE_GRAY:
            return "gray"
        return "rgb"


def parse_ddp_packet(data: bytes) -> Optional[DDPPacket]:
    """Parse raw UDP bytes into a DDPPacket, or return None if invalid."""
    if len(data) < DDP_HEADER_LEN:
        LOG.debug("Ignoring short UDP packet (%d bytes)", len(data))
        return None

    flags1, seq_byte, data_type, dest_id, offset, length = DDP_HEADER_STRUCT.unpack_from(data, 0)
    if (flags1 & DDP_FLAGS1_VER_MASK) != DDP_FLAGS1_VER1:
        LOG.debug("Ignoring unsupported DDP version (flags1=0x%02x)", flags1)
        return None

    has_timecode = bool(flags1 & DDP_FLAGS1_TIMECODE)
    header_len = DDP_TIMECODE_HEADER_LEN if has_timecode else DDP_HEADER_LEN
    if len(data) < header_len:
        LOG.debug("Ignoring truncated DDP timecode header (%d bytes)", len(data))
        return None

    timecode: Optional[int] = None
    if has_timecode:
        (timecode,) = DDP_TIMECODE_STRUCT.unpack_from(data, DDP_HEADER_LEN)

    is_query = bool(flags1 & DDP_FLAGS1_QUERY)
    if is_query:
        payload = b""
    else:
        end = header_len + length
        if len(data) < end:
            LOG.warning(
                "Ignoring truncated DDP payload: declared %d bytes, got %d bytes",
                length,
                len(data) - header_len,
            )
            return None
        payload = data[header_len:end]

    return DDPPacket(
        flags1=flags1,
        sequence=seq_byte & DDP_SEQ_MASK,
        data_type=data_type,
        dest_id=dest_id,
        offset=offset,
        length=length,
        timecode=timecode,
        payload=payload,
    )


def build_ddp_reply(
    dest_id: int,
    payload: bytes,
    *,
    sequence: int = 0,
    offset: int = 0,
    push: bool = True,
    data_type: int = 0,
) -> bytes:
    """Encode a DDP Reply packet (with R flag and optional P flag set)."""
    flags1 = DDP_FLAGS1_VER1 | DDP_FLAGS1_REPLY
    if push:
        flags1 |= DDP_FLAGS1_PUSH
    header = DDP_HEADER_STRUCT.pack(
        flags1,
        sequence & DDP_SEQ_MASK,
        data_type,
        dest_id,
        offset,
        len(payload),
    )
    return header + payload


# ---------------------------------------------------------------------------
# Color Conversion (DDP -> LIFX HSBK)
# ---------------------------------------------------------------------------


def _apply_gamma_and_scale(value: int, gamma: float, brightness_scale: float) -> float:
    norm = max(0.0, min(1.0, value / 255.0))
    if gamma != 1.0 and norm > 0.0:
        norm = norm ** gamma
    return max(0.0, min(1.0, norm * brightness_scale))


def _clamp_kelvin(kelvin: int) -> int:
    return max(LIFX_MIN_KELVIN, min(LIFX_MAX_KELVIN, int(kelvin)))


def rgb_to_hsbk(
    r: int,
    g: int,
    b: int,
    *,
    kelvin: int = LIFX_DEFAULT_KELVIN,
    gamma: float = 1.0,
    brightness_scale: float = 1.0,
) -> HSBK:
    """Convert 8-bit RGB (0..255) to LIFX HSBK (0..65535, Kelvin)."""
    k = _clamp_kelvin(kelvin)
    if r == 0 and g == 0 and b == 0:
        return (0, 0, 0, k)

    rf = _apply_gamma_and_scale(r, gamma, brightness_scale)
    gf = _apply_gamma_and_scale(g, gamma, brightness_scale)
    bf = _apply_gamma_and_scale(b, gamma, brightness_scale)

    if r == g == b:
        # Pure neutral white: use dedicated white LEDs at configured Kelvin.
        return (0, 0, round(rf * 65535), k)

    h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
    return (
        round(h * 65535) % 65536,
        round(s * 65535),
        round(v * 65535),
        k,
    )


def rgbw_to_hsbk(
    r: int,
    g: int,
    b: int,
    w: int,
    *,
    kelvin: int = LIFX_DEFAULT_KELVIN,
    gamma: float = 1.0,
    brightness_scale: float = 1.0,
) -> HSBK:
    """Convert 8-bit RGBW (0..255) to LIFX HSBK, blending the W channel."""
    k = _clamp_kelvin(kelvin)
    if r == 0 and g == 0 and b == 0 and w == 0:
        return (0, 0, 0, k)

    rf = _apply_gamma_and_scale(r, gamma, brightness_scale)
    gf = _apply_gamma_and_scale(g, gamma, brightness_scale)
    bf = _apply_gamma_and_scale(b, gamma, brightness_scale)
    wf = _apply_gamma_and_scale(w, gamma, brightness_scale)

    # Blend white into RGB channels so saturation naturally decreases as W rises.
    rf = min(1.0, rf + wf)
    gf = min(1.0, gf + wf)
    bf = min(1.0, bf + wf)

    h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
    return (
        round(h * 65535) % 65536,
        round(s * 65535),
        round(v * 65535),
        k,
    )


def hsl_to_hsbk(
    h_byte: int,
    s_byte: int,
    l_byte: int,
    *,
    kelvin: int = LIFX_DEFAULT_KELVIN,
    brightness_scale: float = 1.0,
) -> HSBK:
    """Convert 8-bit HSL (0..255) to LIFX HSBK."""
    k = _clamp_kelvin(kelvin)
    h = max(0.0, min(1.0, h_byte / 255.0))
    s = max(0.0, min(1.0, s_byte / 255.0))
    l = max(0.0, min(1.0, l_byte / 255.0))
    rf, gf, bf = colorsys.hls_to_rgb(h, l, s)
    hv, sv, vv = colorsys.rgb_to_hsv(rf, gf, bf)
    vv = max(0.0, min(1.0, vv * brightness_scale))
    return (round(hv * 65535) % 65536, round(sv * 65535), round(vv * 65535), k)


def gray_to_hsbk(
    value: int,
    *,
    kelvin: int = LIFX_DEFAULT_KELVIN,
    gamma: float = 1.0,
    brightness_scale: float = 1.0,
) -> HSBK:
    """Convert 8-bit Grayscale (0..255) to white LIFX HSBK."""
    k = _clamp_kelvin(kelvin)
    vf = _apply_gamma_and_scale(value, gamma, brightness_scale)
    return (0, 0, round(vf * 65535), k)


def bytes_per_pixel(pixel_format: str) -> int:
    if pixel_format == "rgbw":
        return 4
    if pixel_format == "gray":
        return 1
    return 3  # rgb, hsl


def decode_pixels(
    raw: bytes | bytearray | memoryview,
    pixel_format: str,
    *,
    kelvin: int,
    gamma: float,
    brightness_scale: float,
) -> list[HSBK]:
    """Decode raw channel bytes into a list of LIFX HSBK tuples."""
    colors: list[HSBK] = []
    if pixel_format == "rgbw":
        for i in range(0, len(raw) - 3, 4):
            colors.append(
                rgbw_to_hsbk(
                    raw[i],
                    raw[i + 1],
                    raw[i + 2],
                    raw[i + 3],
                    kelvin=kelvin,
                    gamma=gamma,
                    brightness_scale=brightness_scale,
                )
            )
    elif pixel_format == "hsl":
        for i in range(0, len(raw) - 2, 3):
            colors.append(
                hsl_to_hsbk(
                    raw[i],
                    raw[i + 1],
                    raw[i + 2],
                    kelvin=kelvin,
                    brightness_scale=brightness_scale,
                )
            )
    elif pixel_format == "gray":
        for v in raw:
            colors.append(
                gray_to_hsbk(v, kelvin=kelvin, gamma=gamma, brightness_scale=brightness_scale)
            )
    else:
        for i in range(0, len(raw) - 2, 3):
            colors.append(
                rgb_to_hsbk(
                    raw[i],
                    raw[i + 1],
                    raw[i + 2],
                    kelvin=kelvin,
                    gamma=gamma,
                    brightness_scale=brightness_scale,
                )
            )
    return colors


# ---------------------------------------------------------------------------
# Configuration Models
# ---------------------------------------------------------------------------


@dataclass
class LightConfig:
    """Configuration for a single LIFX device mapped into DDP channel space."""

    name: str
    mac: str
    start_channel: int  # 1-based channel number (matching xLights UI)
    ip: Optional[str] = None
    ddp_id: int = DDP_ID_DISPLAY
    mode: str = "auto"  # "auto", "single", or "multizone"
    zones: Optional[int] = None
    pixel_format: Optional[str] = None  # optional override: rgb, rgbw, hsl, gray
    kelvin: Optional[int] = None
    gamma: Optional[float] = None
    brightness_scale: Optional[float] = None
    duration_ms: Optional[int] = None
    auto_power_on: Optional[bool] = None

    @property
    def offset(self) -> int:
        """0-based byte offset in the DDP buffer."""
        return self.start_channel - 1


@dataclass
class ProxyConfig:
    """Top-level proxy configuration."""

    bind: str = "0.0.0.0"
    port: int = DDP_PORT
    max_fps: float = 20.0
    duration_ms: int = 0
    gamma: float = 1.0
    brightness_scale: float = 1.0
    kelvin: int = LIFX_DEFAULT_KELVIN
    auto_power_on: bool = True
    power_refresh_seconds: float = 15.0
    keepalive_seconds: float = 0.0
    frame_timeout_ms: int = 100
    idle_timeout_seconds: float = 0.0
    idle_power_off: bool = False
    discover: bool = False
    discover_interval_seconds: float = 15.0
    broadcast_addr: Optional[str] = None
    device_init_timeout_seconds: float = 3.0
    lights: list[LightConfig] = field(default_factory=list)


def normalize_mac(mac: str) -> str:
    return mac.strip().lower().replace("-", ":")


def load_config(path: str) -> ProxyConfig:
    """Load and validate JSON configuration."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)

    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be a JSON object")

    ddp_cfg = raw.get("ddp", {}) if isinstance(raw.get("ddp"), dict) else {}
    out_cfg = raw.get("output", {}) if isinstance(raw.get("output"), dict) else {}
    disc_cfg = raw.get("discovery", {}) if isinstance(raw.get("discovery"), dict) else {}

    cfg = ProxyConfig(
        bind=str(ddp_cfg.get("bind", raw.get("bind", "0.0.0.0"))),
        port=int(ddp_cfg.get("port", raw.get("port", DDP_PORT))),
        frame_timeout_ms=int(ddp_cfg.get("frame_timeout_ms", raw.get("frame_timeout_ms", 100))),
        max_fps=float(out_cfg.get("max_fps", raw.get("max_fps", 20.0))),
        duration_ms=int(out_cfg.get("duration_ms", raw.get("duration_ms", 0))),
        gamma=float(out_cfg.get("gamma", raw.get("gamma", 1.0))),
        brightness_scale=float(out_cfg.get("brightness_scale", raw.get("brightness_scale", 1.0))),
        kelvin=_clamp_kelvin(int(out_cfg.get("kelvin", raw.get("kelvin", LIFX_DEFAULT_KELVIN)))),
        auto_power_on=bool(out_cfg.get("auto_power_on", raw.get("auto_power_on", True))),
        power_refresh_seconds=float(
            out_cfg.get("power_refresh_seconds", raw.get("power_refresh_seconds", 15.0))
        ),
        keepalive_seconds=float(out_cfg.get("keepalive_seconds", raw.get("keepalive_seconds", 0.0))),
        idle_timeout_seconds=float(
            out_cfg.get("idle_timeout_seconds", raw.get("idle_timeout_seconds", 0.0))
        ),
        idle_power_off=bool(out_cfg.get("idle_power_off", raw.get("idle_power_off", False))),
        discover=bool(disc_cfg.get("enabled", raw.get("discover", False))),
        discover_interval_seconds=float(
            disc_cfg.get("interval_seconds", raw.get("discover_interval_seconds", 15.0))
        ),
        broadcast_addr=disc_cfg.get("broadcast_addr", raw.get("broadcast_addr")),
        device_init_timeout_seconds=float(
            raw.get("device_init_timeout_seconds", 3.0)
        ),
    )

    if cfg.max_fps <= 0:
        raise ValueError("max_fps must be > 0")
    if not (0.0 <= cfg.brightness_scale <= 1.0):
        raise ValueError("brightness_scale must be between 0.0 and 1.0")
    if cfg.gamma <= 0:
        raise ValueError("gamma must be > 0")
    if not (1 <= cfg.port <= 65535):
        raise ValueError("ddp.port must be between 1 and 65535")

    lights_raw = raw.get("lights", [])
    if not isinstance(lights_raw, list):
        raise ValueError("'lights' must be a list")

    for idx, entry in enumerate(lights_raw):
        if not isinstance(entry, dict):
            raise ValueError(f"lights[{idx}] must be an object")
        mac = normalize_mac(str(entry.get("mac", "")))
        if not mac:
            raise ValueError(f"lights[{idx}] requires a 'mac' address")
        start_channel = int(entry.get("start_channel", 0))
        if start_channel < 1:
            raise ValueError(f"lights[{idx}].start_channel must be >= 1 (1-based)")
        mode = str(entry.get("mode", "auto")).lower()
        if mode not in ("auto", "single", "multizone"):
            raise ValueError(f"lights[{idx}].mode must be 'auto', 'single', or 'multizone'")
        zones = int(entry["zones"]) if entry.get("zones") is not None else None
        if zones is not None and zones < 1:
            raise ValueError(f"lights[{idx}].zones must be >= 1")
        pixel_format = entry.get("pixel_format")
        if pixel_format is not None:
            pixel_format = str(pixel_format).lower()
            if pixel_format not in ("rgb", "rgbw", "hsl", "gray"):
                raise ValueError(
                    f"lights[{idx}].pixel_format must be 'rgb', 'rgbw', 'hsl', or 'gray'"
                )
        ip = str(entry["ip"]).strip() if entry.get("ip") else None
        ddp_id = int(entry.get("ddp_id", DDP_ID_DISPLAY))
        if not (1 <= ddp_id <= 249):
            raise ValueError(f"lights[{idx}].ddp_id must be between 1 and 249")

        cfg.lights.append(
            LightConfig(
                name=str(entry.get("name", mac)),
                mac=mac,
                ip=ip,
                start_channel=start_channel,
                ddp_id=ddp_id,
                mode=mode,
                zones=zones,
                pixel_format=pixel_format,
                kelvin=_clamp_kelvin(int(entry["kelvin"])) if "kelvin" in entry else None,
                gamma=float(entry["gamma"]) if "gamma" in entry else None,
                brightness_scale=(
                    float(entry["brightness_scale"]) if "brightness_scale" in entry else None
                ),
                duration_ms=int(entry["duration_ms"]) if "duration_ms" in entry else None,
                auto_power_on=bool(entry["auto_power_on"]) if "auto_power_on" in entry else None,
            )
        )

    if not cfg.lights and not cfg.discover:
        raise ValueError("Configure at least one entry in 'lights' or enable discovery")

    return cfg


# ---------------------------------------------------------------------------
# aiolifx Integration Helpers
# ---------------------------------------------------------------------------


def _import_aiolifx() -> tuple[Any, Any, dict[int, Any], Any]:
    """Import aiolifx lazily so pure DDP/color helpers can run without it."""
    try:
        import aiolifx.aiolifx as alix
        from aiolifx.connection import LIFXConnection
        from aiolifx.msgtypes import MultiZoneSetExtendedColorZones
        from aiolifx.products import products_dict
    except ImportError as exc:
        raise RuntimeError(
            "aiolifx is not installed or failed to import. Install it with: pip install aiolifx"
        ) from exc
    return alix, LIFXConnection, products_dict, MultiZoneSetExtendedColorZones


def _detect_multizone_capabilities(device: Any, products_dict: dict[int, Any]) -> tuple[bool, bool]:
    """Return (is_multizone, supports_extended) for an aiolifx Light."""
    product_id = getattr(device, "product", None)
    product_info = products_dict.get(product_id) if product_id is not None else None
    if product_info is not None:
        is_mz = bool(getattr(product_info, "multizone", False))
        is_ext = bool(getattr(product_info, "extended_multizone", False))
        return is_mz or is_ext, is_ext

    # Fallback for mocks or older wrappers exposing attributes directly.
    is_ext = bool(getattr(device, "support_extended_multizone", False))
    is_mz = is_ext or bool(getattr(device, "support_multizone", False))
    return is_mz, is_ext


def _call_set_extended_color_zones(
    device: Any,
    colors: list[HSBK],
    duration_ms: int,
    msg_cls: Any = None,
) -> None:
    """Send extended multizone updates across aiolifx 1.2.x (chunked cleanly at 82 zones)."""
    if not colors:
        return

    # Send exact 82-zone chunks directly when possible to avoid aiolifx 1.2.x sending
    # an extra empty segment when len(colors) is a multiple of 82, and to apply atomically.
    if msg_cls is not None and callable(getattr(device, "fire_and_forget", None)):
        total = len(colors)
        for zone_index in range(0, total, LIFX_MAX_EXTENDED_ZONES):
            chunk = [list(c) for c in colors[zone_index : zone_index + LIFX_MAX_EXTENDED_ZONES]]
            is_last = (zone_index + len(chunk)) >= total
            args = {
                "duration": duration_ms,
                "apply": 1 if is_last else 0,
                "zone_index": zone_index,
                "colors_count": len(chunk),
                "colors": chunk,
            }
            device.fire_and_forget(msg_cls, args, num_repeats=1)
        if getattr(device, "color_zones", None) is not None and len(device.color_zones) >= total:
            for i, c in enumerate(colors):
                device.color_zones[i] = c
        return

    payload_colors = [list(c) for c in colors]
    method = device.set_extended_color_zones
    params = list(inspect.signature(method).parameters.values())
    param_names = [p.name for p in params]

    kwargs: dict[str, Any] = {}
    if "duration" in param_names:
        kwargs["duration"] = duration_ms
    if "apply" in param_names:
        kwargs["apply"] = 1
    if "rapid" in param_names:
        kwargs["rapid"] = True

    if param_names and param_names[0] in ("zone_index", "index"):
        kwargs[param_names[0]] = 0
        if "colors" in param_names:
            kwargs["colors"] = payload_colors
        if "colors_count" in param_names:
            kwargs["colors_count"] = len(payload_colors)
        method(**kwargs)
    else:
        method(payload_colors, len(payload_colors), **kwargs)


def _call_set_color_zones_rle(
    device: Any,
    colors: list[HSBK],
    duration_ms: int,
) -> None:
    """Send legacy multizone updates using run-length encoding for fewer packets."""
    if not colors:
        return
    runs: list[tuple[int, int, HSBK]] = []
    start = 0
    current = colors[0]
    for idx in range(1, len(colors)):
        if colors[idx] != current:
            runs.append((start, idx - 1, current))
            start = idx
            current = colors[idx]
    runs.append((start, len(colors) - 1, current))

    for run_idx, (s_idx, e_idx, color) in enumerate(runs):
        is_last = run_idx == len(runs) - 1
        device.set_color_zones(
            s_idx,
            e_idx,
            list(color),
            duration=duration_ms,
            apply=1 if is_last else 0,
            rapid=True,
        )


def _create_discovery(
    alix: Any,
    loop: asyncio.AbstractEventLoop,
    registry: Any,
    broadcast_addr: Optional[str],
    discovery_interval: Optional[float] = None,
) -> Any:
    """Construct aiolifx.LifxDiscovery passing supported network/interval kwargs."""
    params = inspect.signature(alix.LifxDiscovery.__init__).parameters
    kwargs: dict[str, Any] = {}
    if broadcast_addr:
        for param_name in ("broadcast_ip", "broadcast_addr", "broadcast_address"):
            if param_name in params:
                kwargs[param_name] = broadcast_addr
                break
    if discovery_interval is not None and "discovery_interval" in params:
        kwargs["discovery_interval"] = discovery_interval
    return alix.LifxDiscovery(loop, registry, **kwargs)


def _close_connection(connection: Any) -> None:
    if connection is None:
        return
    for meth in ("async_stop", "close"):
        closer = getattr(connection, meth, None)
        if callable(closer):
            try:
                closer()
            except Exception:
                LOG.debug("Error calling LIFXConnection.%s", meth, exc_info=True)
            return


# ---------------------------------------------------------------------------
# LIFX Target Wrapper
# ---------------------------------------------------------------------------


class LIFXTarget:
    """Manages state, capability detection, rate limiting, and output for one LIFX light."""

    def __init__(
        self,
        cfg: LightConfig,
        global_cfg: ProxyConfig,
        products_dict: Optional[dict[int, Any]] = None,
        ext_mz_msg_cls: Any = None,
    ) -> None:
        self.cfg = cfg
        self.global_cfg = global_cfg
        self._products_dict = products_dict or {}
        self._ext_mz_msg_cls = ext_mz_msg_cls
        self.connection: Any = None
        self.device: Any = None
        self.is_multizone: bool = cfg.mode == "multizone"
        self.supports_extended: bool = False
        self.zone_count: int = cfg.zones if cfg.zones is not None else 1

        self._last_sent: Optional[list[HSBK]] = None
        self._last_send_time: float = 0.0
        self._last_power_poll_time: float = 0.0
        self._power_ensured: bool = False
        self._force_power_on: bool = False
        self._last_had_brightness: bool = False
        self._pending_colors: Optional[list[HSBK]] = None
        self._on_heal_needed: Optional[Callable[[], None]] = None
        self._reconnecting: bool = False

    @property
    def kelvin(self) -> int:
        return self.cfg.kelvin if self.cfg.kelvin is not None else self.global_cfg.kelvin

    @property
    def gamma(self) -> float:
        return self.cfg.gamma if self.cfg.gamma is not None else self.global_cfg.gamma

    @property
    def brightness_scale(self) -> float:
        return (
            self.cfg.brightness_scale
            if self.cfg.brightness_scale is not None
            else self.global_cfg.brightness_scale
        )

    @property
    def duration_ms(self) -> int:
        return (
            self.cfg.duration_ms if self.cfg.duration_ms is not None else self.global_cfg.duration_ms
        )

    @property
    def auto_power_on(self) -> bool:
        return (
            self.cfg.auto_power_on
            if self.cfg.auto_power_on is not None
            else self.global_cfg.auto_power_on
        )

    @property
    def pixel_count(self) -> int:
        if self.cfg.mode == "single":
            return 1
        if self.cfg.zones is not None:
            return self.cfg.zones
        if self.is_multizone:
            return max(1, self.zone_count)
        return 1

    def byte_length(self, default_format: str = "rgb") -> int:
        fmt = self.cfg.pixel_format or default_format
        return self.pixel_count * bytes_per_pixel(fmt)

    async def attach_direct(self, lifx_connection_cls: Any) -> None:
        """Open a direct unicast LIFXConnection using configured IP and MAC."""
        if not self.cfg.ip:
            return
        if self.connection is not None:
            _close_connection(self.connection)
            self.connection = None
        LOG.info("Connecting to LIFX light '%s' (%s @ %s)", self.cfg.name, self.cfg.mac, self.cfg.ip)
        self.connection = lifx_connection_cls(self.cfg.ip, self.cfg.mac)
        await self.connection.async_setup()
        self.device = self.connection.device
        self._reset_delivery_state()
        await self.probe_device()

    async def attach_discovered(self, device: Any) -> None:
        """Attach an aiolifx Light discovered via LifxDiscovery."""
        if self.device is device:
            return
        if self.connection is not None:
            _close_connection(self.connection)
            self.connection = None
        self.device = device
        self._reset_delivery_state()
        ip_addr = getattr(device, "ip_addr", "?")
        LOG.info("Attached discovered LIFX light '%s' (%s @ %s)", self.cfg.name, self.cfg.mac, ip_addr)
        await self.probe_device()

    def _reset_delivery_state(self) -> None:
        """Clear cached delivery/power state so the next frame refreshes the bulb."""
        self._last_sent = None
        self._power_ensured = False
        self._force_power_on = False
        self._last_had_brightness = False

    def transport_is_closing(self) -> bool:
        transport = getattr(self.device, "transport", None)
        is_closing = getattr(transport, "is_closing", None)
        if callable(is_closing):
            try:
                return bool(is_closing())
            except Exception:
                return False
        return False

    def request_power_refresh(self, now: float, interval_seconds: float) -> bool:
        """Poll get_power() periodically to detect external power-offs or bulb reboots."""
        device = self.device
        if device is None or interval_seconds <= 0 or not self.auto_power_on:
            return False
        if now - self._last_power_poll_time < interval_seconds:
            return False
        get_power = getattr(device, "get_power", None)
        if not callable(get_power):
            return False

        self._last_power_poll_time = now

        def _on_power_reply(_dev: Any, resp: Any) -> None:
            if resp is None:
                LOG.debug("Power poll timed out for '%s'", self.cfg.name)
                return
            power_level = getattr(resp, "power_level", None)
            if power_level == 0:
                self._power_ensured = False
                if self._last_had_brightness:
                    LOG.info(
                        "Self-heal: '%s' reported power=OFF during active stream; restoring power and color",
                        self.cfg.name,
                    )
                    self._force_power_on = True
                    if self._pending_colors is None and self._last_sent is not None:
                        self._pending_colors = list(self._last_sent)
                    self._last_sent = None
                    if self._on_heal_needed is not None:
                        self._on_heal_needed()

        try:
            get_power(callb=_on_power_reply)
            return True
        except TypeError:
            try:
                get_power()
                return True
            except Exception:
                LOG.debug("Power poll failed for '%s'", self.cfg.name, exc_info=True)
                return False
        except Exception:
            LOG.debug("Power poll failed for '%s'", self.cfg.name, exc_info=True)
            return False

    async def probe_device(self) -> None:
        """Query version/firmware/power/multizone capabilities from the light."""
        device = self.device
        if device is None:
            return

        for meth in ("get_version", "get_hostfirmware", "get_power", "get_label"):
            fn = getattr(device, meth, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    LOG.debug("%s failed for %s", meth, self.cfg.name, exc_info=True)

        deadline = time.monotonic() + self.global_cfg.device_init_timeout_seconds
        while time.monotonic() < deadline:
            has_ver = getattr(device, "product", None) is not None
            has_fw = getattr(device, "host_firmware_version", None) is not None
            if has_ver and has_fw:
                break
            await asyncio.sleep(0.05)

        detected_mz, detected_ext = _detect_multizone_capabilities(device, self._products_dict)
        if self.cfg.mode == "single":
            self.is_multizone = False
        elif self.cfg.mode == "multizone":
            self.is_multizone = True
            self.supports_extended = detected_ext
        else:
            self.is_multizone = detected_mz
            self.supports_extended = detected_ext

        if self.is_multizone:
            zone_getter = (
                getattr(device, "get_extended_color_zones", None)
                if self.supports_extended
                else getattr(device, "get_all_color_zones", None)
            )
            if callable(zone_getter):
                try:
                    zone_getter(zones_count=self.cfg.zones)
                except TypeError:
                    try:
                        zone_getter()
                    except Exception:
                        LOG.debug("Zone query failed for %s", self.cfg.name, exc_info=True)
                except Exception:
                    LOG.debug("Zone query failed for %s", self.cfg.name, exc_info=True)
            zone_deadline = time.monotonic() + 1.5
            while time.monotonic() < zone_deadline:
                zones_count = getattr(device, "zones_count", None)
                zones = getattr(device, "color_zones", None)
                if zones_count and zones_count > 1:
                    if self.cfg.zones is None:
                        self.zone_count = zones_count
                    break
                if zones:
                    if self.cfg.zones is None:
                        self.zone_count = len(zones)
                    break
                await asyncio.sleep(0.05)

        label = getattr(device, "label", None) or self.cfg.name
        LOG.info(
            "Ready: '%s' (label='%s', mac=%s, mode=%s, zones=%d, extended=%s)",
            self.cfg.name,
            label,
            self.cfg.mac,
            "multizone" if self.is_multizone else "single",
            self.pixel_count,
            self.supports_extended,
        )

    def stage_colors(self, colors: list[HSBK]) -> None:
        """Stage the latest HSBK frame for this light (coalesces rapid updates)."""
        if not colors:
            return
        self._pending_colors = colors[: self.pixel_count]

    def flush(self, now: float, min_interval: float) -> bool:
        """Send staged colors if rate limit allows and state changed or keepalive due.

        Returns True if a packet was transmitted.
        """
        device = self.device
        if device is None or self._pending_colors is None:
            return False

        if now - self._last_send_time < min_interval:
            return False

        colors = self._pending_colors
        keepalive = self.global_cfg.keepalive_seconds
        unchanged = self._last_sent == colors
        keepalive_due = keepalive > 0 and (now - self._last_send_time) >= keepalive

        if unchanged and not keepalive_due and not self._force_power_on:
            self._pending_colors = None
            return False

        has_brightness = any(c[2] > 0 for c in colors)
        woke_from_black = has_brightness and not self._last_had_brightness

        self._pending_colors = None
        self._last_sent = list(colors)
        self._last_send_time = now
        self._last_had_brightness = has_brightness

        try:
            if self.auto_power_on and has_brightness:
                power_level = getattr(device, "power_level", None)
                if (
                    self._force_power_on
                    or woke_from_black
                    or power_level == 0
                    or (power_level is None and not self._power_ensured)
                ):
                    # aiolifx Light.set_power accepts True/1/"on" (NOT 65535!).
                    device.set_power(True, duration=0, rapid=True)
                    self._power_ensured = True
                    self._force_power_on = False

            if self.is_multizone:
                if self.supports_extended and hasattr(device, "set_extended_color_zones"):
                    _call_set_extended_color_zones(
                        device, colors, self.duration_ms, msg_cls=self._ext_mz_msg_cls
                    )
                elif hasattr(device, "set_color_zones"):
                    _call_set_color_zones_rle(device, colors, self.duration_ms)
                else:
                    device.set_color(list(colors[0]), duration=self.duration_ms, rapid=True)
            else:
                device.set_color(list(colors[0]), duration=self.duration_ms, rapid=True)
            return True
        except Exception:
            LOG.exception("Failed sending frame to LIFX light '%s'", self.cfg.name)
            return False

    def power_off(self) -> None:
        if self.device is None:
            return
        try:
            device = self.device
            device.set_power(False, duration=self.duration_ms, rapid=True)
            self._power_ensured = False
            self._force_power_on = False
            self._last_had_brightness = False
            self._last_sent = None
        except Exception:
            LOG.debug("Failed powering off '%s'", self.cfg.name, exc_info=True)

    def blackout(self) -> None:
        if self.device is None:
            return
        black = [(0, 0, 0, self.kelvin)] * self.pixel_count
        self.stage_colors(black)
        self.flush(time.monotonic(), min_interval=0.0)

    def close(self) -> None:
        if self.connection is not None:
            _close_connection(self.connection)
            self.connection = None


# ---------------------------------------------------------------------------
# Discovery Registry
# ---------------------------------------------------------------------------


class DiscoveryRegistry:
    """Adapter class required by aiolifx.LifxDiscovery (register/unregister)."""

    def __init__(self, on_register: Callable[[Any], None], on_unregister: Callable[[Any], None]) -> None:
        self._on_register = on_register
        self._on_unregister = on_unregister

    def register(self, bulb: Any) -> None:
        self._on_register(bulb)

    def unregister(self, bulb: Any) -> None:
        self._on_unregister(bulb)


# ---------------------------------------------------------------------------
# DDP Server Protocol & Proxy Coordinator
# ---------------------------------------------------------------------------


class LIFXDDPProxy:
    """Coordinates DDP reception, frame buffering, discovery, and LIFX output."""

    def __init__(self, cfg: ProxyConfig) -> None:
        self.cfg = cfg
        self.targets: list[LIFXTarget] = [LIFXTarget(lc, cfg) for lc in cfg.lights]
        self._targets_by_mac: dict[str, LIFXTarget] = {t.cfg.mac: t for t in self.targets}

        self._buffers: dict[int, bytearray] = {}
        self._formats: dict[int, str] = {}
        self._dirty_ids: set[int] = set()
        self._last_seq_offset: dict[tuple[str, int], tuple[int, int]] = {}
        self._last_packet_time: float = 0.0
        self._last_dirty_time: float = 0.0
        self._last_unmatched_warn_time: float = 0.0
        self._idle_handled: bool = True

        self._frame_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._discovery: Any = None
        self._alix: Any = None
        self._lifx_connection_cls: Any = None
        self._products_dict: dict[int, Any] = {}
        self._ext_mz_msg_cls: Any = None
        for target in self.targets:
            target._on_heal_needed = self._frame_event.set
        self._next_auto_channel: int = self._compute_next_free_channel()
        self._attach_tasks: set[asyncio.Task[Any]] = set()

        self.stats_packets = 0
        self.stats_dropped_dups = 0
        self.stats_queries = 0
        self.stats_frames_sent = 0

    def _compute_next_free_channel(self) -> int:
        highest = 0
        for t in self.targets:
            end = t.cfg.start_channel + t.byte_length() - 1
            if end > highest:
                highest = end
        return highest + 1

    def _local_mac_string(self) -> str:
        if self.targets:
            return self.targets[0].cfg.mac
        return "00:00:00:00:00:00"

    def _ensure_buffer(self, dest_id: int, required_len: int) -> bytearray:
        buf = self._buffers.get(dest_id)
        if buf is None:
            buf = bytearray(required_len)
            self._buffers[dest_id] = buf
        elif len(buf) < required_len:
            buf.extend(b"\x00" * (required_len - len(buf)))
        return buf

    def total_channels(self) -> int:
        highest = 0
        for t in self.targets:
            end = t.cfg.offset + t.byte_length()
            if end > highest:
                highest = end
        return highest

    def _targets_for_id(self, dest_id: int) -> list[LIFXTarget]:
        if dest_id == DDP_ID_ALL:
            return list(self.targets)
        return [t for t in self.targets if t.cfg.ddp_id == dest_id]

    def _handle_query(self, packet: DDPPacket, addr: tuple[str, int]) -> None:
        self.stats_queries += 1
        if self._transport is None:
            return

        if packet.dest_id == DDP_ID_STATUS:
            doc = {
                "status": {
                    "man": "lifx_ddp",
                    "mod": "LIFX DDP Proxy",
                    "ver": PROXY_VERSION,
                    "mac": self._local_mac_string(),
                    "push": True,
                    "ntp": False,
                }
            }
            full = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        elif packet.dest_id == DDP_ID_CONFIG:
            doc = {
                "config": {
                    "ip": self.cfg.bind,
                    "ports": [
                        {
                            "port": 0,
                            "ts": 0,
                            "l": self.total_channels() // 3,
                            "ss": 0,
                        }
                    ],
                }
            }
            full = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        else:
            full = b""

        if packet.length > 0 and full:
            payload = full[packet.offset : packet.offset + packet.length]
        elif packet.offset > 0 and full:
            payload = full[packet.offset :]
        else:
            payload = full

        reply = build_ddp_reply(
            packet.dest_id,
            payload,
            sequence=packet.sequence,
            offset=packet.offset,
            push=True,
        )
        self._transport.sendto(reply, addr)
        LOG.debug("Replied to DDP query id=%d from %s:%d (%d bytes)", packet.dest_id, addr[0], addr[1], len(payload))

    def handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """Process one incoming UDP datagram."""
        packet = parse_ddp_packet(data)
        if packet is None or packet.is_reply:
            return

        if packet.is_query:
            self._handle_query(packet, addr)
            return

        if packet.is_storage:
            LOG.debug("Ignoring DDP storage-flag packet (id=%d)", packet.dest_id)
            return

        # Duplicate filtering when sender uses non-zero sequence numbers.
        if packet.sequence != 0:
            key = (addr[0], packet.dest_id)
            marker = (packet.sequence, packet.offset)
            if self._last_seq_offset.get(key) == marker:
                self.stats_dropped_dups += 1
                return
            self._last_seq_offset[key] = marker

        self.stats_packets += 1
        now = time.monotonic()
        self._last_packet_time = now
        self._idle_handled = False

        if packet.payload:
            end = packet.offset + len(packet.payload)
            LOG.debug(
                "DDP packet id=%d offset=%d (ch %d..%d) len=%d seq=%d type=%s push=%s from %s:%d",
                packet.dest_id,
                packet.offset,
                packet.offset + 1,
                end,
                len(packet.payload),
                packet.sequence,
                packet.pixel_format,
                packet.is_push,
                addr[0],
                addr[1],
            )
            self._warn_if_unmatched(packet, end, now)
            buf = self._ensure_buffer(packet.dest_id, end)
            buf[packet.offset : end] = packet.payload
            self._formats[packet.dest_id] = packet.pixel_format
            self._dirty_ids.add(packet.dest_id)
            self._last_dirty_time = now

        if packet.is_push:
            self._stage_dirty_ids()
            self._frame_event.set()

    def _warn_if_unmatched(self, packet: DDPPacket, end: int, now: float) -> None:
        """Emit a rate-limited warning when a DDP packet hits no configured light."""
        if not self.targets:
            return
        if now - self._last_unmatched_warn_time < 10.0:
            return

        targets = self._targets_for_id(packet.dest_id)
        if not targets:
            self._last_unmatched_warn_time = now
            LOG.warning(
                "Received DDP packet for id=%d, but no configured lights use that ddp_id",
                packet.dest_id,
            )
            return

        pkt_start = packet.offset
        default_fmt = packet.pixel_format
        for target in targets:
            t_start = target.cfg.offset
            t_end = t_start + target.byte_length(default_fmt)
            if pkt_start < t_end and end > t_start:
                return

        self._last_unmatched_warn_time = now
        min_ch = min(t.cfg.start_channel for t in targets)
        max_ch = max(t.cfg.start_channel + t.byte_length(default_fmt) - 1 for t in targets)
        LOG.warning(
            "DDP packet id=%d offset=%d (channels %d..%d) did not match any configured light "
            "(configured range: %d..%d). If xLights is sending absolute show channels, "
            "uncheck 'Keep Channel Numbers' on the DDP controller in xLights (or update "
            "start_channel in config.json).",
            packet.dest_id,
            pkt_start,
            pkt_start + 1,
            end,
            min_ch,
            max_ch,
        )

    def _stage_dirty_ids(self) -> None:
        if not self._dirty_ids:
            return
        dirty = list(self._dirty_ids)
        self._dirty_ids.clear()

        for dest_id in dirty:
            buf = self._buffers.get(dest_id)
            if not buf:
                continue
            default_fmt = self._formats.get(dest_id, "rgb")
            for target in self._targets_for_id(dest_id):
                fmt = target.cfg.pixel_format or default_fmt
                start = target.cfg.offset
                length = target.byte_length(default_fmt)
                end = start + length
                if start >= len(buf):
                    continue
                slice_view = memoryview(buf)[start : min(end, len(buf))]
                colors = decode_pixels(
                    slice_view,
                    fmt,
                    kelvin=target.kelvin,
                    gamma=target.gamma,
                    brightness_scale=target.brightness_scale,
                )
                if colors:
                    target.stage_colors(colors)

    def _on_bulb_discovered(self, bulb: Any) -> None:
        mac = normalize_mac(getattr(bulb, "mac_addr", ""))
        if not mac:
            return

        target = self._targets_by_mac.get(mac)
        if target is None:
            if not self.cfg.discover:
                return
            is_mz, _ = _detect_multizone_capabilities(bulb, self._products_dict)
            label = getattr(bulb, "label", None) or mac
            lc = LightConfig(
                name=label,
                mac=mac,
                ip=getattr(bulb, "ip_addr", None),
                start_channel=self._next_auto_channel,
                mode="multizone" if is_mz else "single",
            )
            target = LIFXTarget(
                lc,
                self.cfg,
                products_dict=self._products_dict,
                ext_mz_msg_cls=self._ext_mz_msg_cls,
            )
            target._on_heal_needed = self._frame_event.set
            self.targets.append(target)
            self._targets_by_mac[mac] = target
            LOG.info(
                "Auto-discovered new LIFX light '%s' (%s) assigned at start_channel=%d",
                lc.name,
                mac,
                lc.start_channel,
            )

        task = asyncio.create_task(self._attach_and_update_channel_cursor(target, bulb))
        self._attach_tasks.add(task)
        task.add_done_callback(self._attach_tasks.discard)

    async def _attach_and_update_channel_cursor(self, target: LIFXTarget, bulb: Any) -> None:
        await target.attach_discovered(bulb)
        end = target.cfg.start_channel + target.byte_length() - 1
        if end >= self._next_auto_channel:
            self._next_auto_channel = end + 1

    def _on_bulb_unregistered(self, bulb: Any) -> None:
        mac = normalize_mac(getattr(bulb, "mac_addr", ""))
        target = self._targets_by_mac.get(mac)
        if target is not None:
            LOG.warning("LIFX light '%s' (%s) went offline", target.cfg.name, mac)

    def _schedule_reconnect(self, target: LIFXTarget) -> None:
        if target._reconnecting or not target.cfg.ip or self._lifx_connection_cls is None:
            return
        target._reconnecting = True
        LOG.info("Self-heal: reconnecting closed transport for '%s'", target.cfg.name)

        async def _reconnect() -> None:
            try:
                await target.attach_direct(self._lifx_connection_cls)
            except Exception:
                LOG.warning("Self-heal reconnect failed for '%s'", target.cfg.name, exc_info=True)
            finally:
                target._reconnecting = False

        task = asyncio.create_task(_reconnect())
        self._attach_tasks.add(task)
        task.add_done_callback(self._attach_tasks.discard)

    async def _flush_loop(self) -> None:
        min_interval = 1.0 / self.cfg.max_fps
        frame_timeout = self.cfg.frame_timeout_ms / 1000.0 if self.cfg.frame_timeout_ms > 0 else 0.0
        power_refresh = self.cfg.power_refresh_seconds

        while not self._stop_event.is_set():
            wait_s = 0.05 if (self._dirty_ids or self.cfg.idle_timeout_seconds > 0) else 0.5
            try:
                await asyncio.wait_for(self._frame_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass
            self._frame_event.clear()

            now = time.monotonic()

            # Flush dirty frames even if a sender omitted the Push flag.
            if self._dirty_ids and frame_timeout > 0 and (now - self._last_dirty_time) >= frame_timeout:
                self._stage_dirty_ids()

            # Transmit latest staged frame for each target obeying max_fps.
            sent_any = False
            stream_active = self._last_packet_time > 0 and not self._idle_handled
            for target in self.targets:
                if target.transport_is_closing():
                    self._schedule_reconnect(target)
                    continue
                if target.flush(now, min_interval):
                    sent_any = True
                if stream_active and power_refresh > 0:
                    target.request_power_refresh(now, power_refresh)
            if sent_any:
                self.stats_frames_sent += 1

            # Handle idle timeout when no DDP packets have arrived recently.
            if (
                self.cfg.idle_timeout_seconds > 0
                and not self._idle_handled
                and self._last_packet_time > 0
                and (now - self._last_packet_time) >= self.cfg.idle_timeout_seconds
            ):
                self._idle_handled = True
                if self.cfg.idle_power_off:
                    LOG.info("DDP idle for %.1fs; powering off LIFX lights", self.cfg.idle_timeout_seconds)
                    for target in self.targets:
                        target.power_off()
                else:
                    LOG.info("DDP idle for %.1fs; blacking out LIFX lights", self.cfg.idle_timeout_seconds)
                    for target in self.targets:
                        target.blackout()

    async def run(self) -> None:
        """Start DDP listener, connect/discover LIFX lights, and run until stopped."""
        alix, lifx_connection_cls, products_dict, ext_mz_msg_cls = _import_aiolifx()
        self._alix = alix
        self._lifx_connection_cls = lifx_connection_cls
        self._products_dict = products_dict
        self._ext_mz_msg_cls = ext_mz_msg_cls
        for target in self.targets:
            target._products_dict = products_dict
            target._ext_mz_msg_cls = ext_mz_msg_cls
        loop = asyncio.get_running_loop()

        # Open direct connections for statically configured lights with IPs.
        direct_tasks = [
            target.attach_direct(lifx_connection_cls)
            for target in self.targets
            if target.cfg.ip
        ]
        if direct_tasks:
            await asyncio.gather(*direct_tasks, return_exceptions=True)

        # Start LAN discovery when enabled or when any configured light omits its IP.
        needs_discovery = self.cfg.discover or any(not t.cfg.ip for t in self.targets)
        if needs_discovery:
            registry = DiscoveryRegistry(self._on_bulb_discovered, self._on_bulb_unregistered)
            self._discovery = _create_discovery(
                alix,
                loop,
                registry,
                self.cfg.broadcast_addr,
                discovery_interval=self.cfg.discover_interval_seconds,
            )
            self._discovery.start()
            LOG.info("LIFX LAN discovery started")

        # Bind DDP UDP listener.
        protocol_factory = lambda: _DDPDatagramProtocol(self)
        transport, _ = await loop.create_datagram_endpoint(
            protocol_factory,
            local_addr=(self.cfg.bind, self.cfg.port),
            family=socket.AF_INET,
        )
        self._transport = transport
        LOG.info(
            "Listening for DDP on %s:%d (max_fps=%.1f, lights=%d, discovery=%s)",
            self.cfg.bind,
            self.cfg.port,
            self.cfg.max_fps,
            len(self.targets),
            needs_discovery,
        )

        flush_task = asyncio.create_task(self._flush_loop())
        try:
            await self._stop_event.wait()
        finally:
            LOG.info(
                "Shutting down (packets=%d, dup_dropped=%d, queries=%d, flushes=%d)",
                self.stats_packets,
                self.stats_dropped_dups,
                self.stats_queries,
                self.stats_frames_sent,
            )
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)

            if self._attach_tasks:
                for task in list(self._attach_tasks):
                    task.cancel()
                await asyncio.gather(*self._attach_tasks, return_exceptions=True)

            if self._transport is not None:
                self._transport.close()
                self._transport = None

            if self._discovery is not None:
                try:
                    self._discovery.cleanup()
                except Exception:
                    LOG.debug("Error cleaning up discovery", exc_info=True)
                self._discovery = None

            for target in self.targets:
                target.close()

    def stop(self) -> None:
        self._stop_event.set()
        self._frame_event.set()


class _DDPDatagramProtocol(asyncio.DatagramProtocol):
    """asyncio DatagramProtocol forwarding incoming UDP datagrams to LIFXDDPProxy."""

    def __init__(self, proxy: LIFXDDPProxy) -> None:
        self._proxy = proxy

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._proxy.handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        LOG.warning("DDP UDP socket error: %s", exc)


# ---------------------------------------------------------------------------
# Discovery CLI Helper
# ---------------------------------------------------------------------------


async def run_discover_cli(seconds: float, broadcast_addr: Optional[str]) -> int:
    """Scan the LAN for LIFX lights and print a ready-to-use config snippet."""
    alix, _, products_dict, _ = _import_aiolifx()
    loop = asyncio.get_running_loop()
    found: dict[str, Any] = {}

    def on_reg(bulb: Any) -> None:
        mac = normalize_mac(getattr(bulb, "mac_addr", ""))
        if not mac or mac in found:
            return
        found[mac] = bulb
        for meth in ("get_version", "get_hostfirmware", "get_label"):
            fn = getattr(bulb, meth, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def on_unreg(_bulb: Any) -> None:
        pass

    registry = DiscoveryRegistry(on_reg, on_unreg)
    print(f"Scanning for LIFX lights for {seconds:.1f}s...", file=sys.stderr)
    # Redirect any stray stdout output from dependencies to stderr so stdout stays pure JSON.
    with contextlib.redirect_stdout(sys.stderr):
        discovery = _create_discovery(alix, loop, registry, broadcast_addr)
        discovery.start()
        try:
            await asyncio.sleep(seconds)
            # Query zones for any discovered multizone lights.
            for bulb in found.values():
                is_mz, is_ext = _detect_multizone_capabilities(bulb, products_dict)
                if is_ext:
                    try:
                        bulb.get_extended_color_zones()
                    except Exception:
                        pass
                elif is_mz:
                    try:
                        bulb.get_all_color_zones()
                    except Exception:
                        pass
            await asyncio.sleep(1.5)
        finally:
            discovery.cleanup()

    if not found:
        print("No LIFX lights found on the local network.", file=sys.stderr)
        return 1

    lights_cfg: list[dict[str, Any]] = []
    next_channel = 1
    for mac in sorted(found):
        bulb = found[mac]
        label = getattr(bulb, "label", None) or mac
        ip = getattr(bulb, "ip_addr", "")
        is_mz, _ = _detect_multizone_capabilities(bulb, products_dict)
        zones_count = getattr(bulb, "zones_count", 1)
        zones_data = getattr(bulb, "color_zones", None)
        if is_mz:
            zone_count = zones_count if zones_count and zones_count > 1 else (len(zones_data) if zones_data else 1)
        else:
            zone_count = 1

        entry: dict[str, Any] = {
            "name": label,
            "mac": mac,
            "ip": ip,
            "ddp_id": DDP_ID_DISPLAY,
            "start_channel": next_channel,
            "mode": "multizone" if is_mz else "single",
        }
        if is_mz:
            entry["zones"] = zone_count
        lights_cfg.append(entry)
        next_channel += zone_count * 3

    config_doc = {
        "ddp": {
            "bind": "0.0.0.0",
            "port": DDP_PORT,
            "frame_timeout_ms": 100,
        },
        "output": {
            "max_fps": 20,
            "duration_ms": 0,
            "gamma": 1.0,
            "brightness_scale": 1.0,
            "kelvin": LIFX_DEFAULT_KELVIN,
            "auto_power_on": True,
            "power_refresh_seconds": 15,
            "keepalive_seconds": 0,
            "idle_timeout_seconds": 0,
            "idle_power_off": False,
        },
        "discovery": {
            "enabled": False,
            "interval_seconds": 15,
            "broadcast_addr": broadcast_addr,
        },
        "lights": lights_cfg,
    }
    sys.stdout.write(json.dumps(config_doc, indent=2) + "\n")
    sys.stdout.flush()
    print(f"\nDiscovered {len(lights_cfg)} light(s), total RGB channels: {next_channel - 1}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Proxy DDP (UDP 4048) from xLights to multiple LIFX lights via aiolifx."
    )
    parser.add_argument(
        "-c",
        "--config",
        default=os.environ.get("LIFX_DDP_CONFIG", "/etc/lifx-ddp/config.json"),
        help="Path to JSON configuration file (default: %(default)s)",
    )
    parser.add_argument(
        "--bind",
        help="Override DDP listen address from config",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Override DDP UDP port from config (default: 4048)",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Scan the LAN for LIFX lights and print a starter config.json, then exit",
    )
    parser.add_argument(
        "--discover-seconds",
        type=float,
        default=5.0,
        help="Seconds to scan in --discover mode (default: %(default)s)",
    )
    parser.add_argument(
        "--broadcast-addr",
        help="Optional UDP broadcast address for LIFX discovery (e.g. 192.168.1.255)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity (default: %(default)s)",
    )
    return parser.parse_args(argv)


async def _run_service(cfg: ProxyConfig) -> None:
    proxy = LIFXDDPProxy(cfg)
    loop = asyncio.get_running_loop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, proxy.stop)
        except NotImplementedError:
            # Windows fallback for local testing.
            signal.signal(sig, lambda _s, _f: proxy.stop())

    await proxy.run()


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if args.discover:
        return asyncio.run(run_discover_cli(args.discover_seconds, args.broadcast_addr))

    try:
        cfg = load_config(args.config)
    except Exception as exc:
        LOG.error("Failed to load config '%s': %s", args.config, exc)
        return 2

    if args.bind:
        cfg.bind = args.bind
    if args.port is not None:
        cfg.port = args.port
    if args.broadcast_addr:
        cfg.broadcast_addr = args.broadcast_addr

    try:
        asyncio.run(_run_service(cfg))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        LOG.error("Fatal error: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
