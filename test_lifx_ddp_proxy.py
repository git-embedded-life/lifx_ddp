"""Unit tests for lifx_ddp_proxy (uses mocks; no network or aiolifx required)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import lifx_ddp_proxy as mod


def _import_real_aiolifx_for_tests():
    """Import installed aiolifx, stubbing unused curses on Windows if needed."""
    added_stub = False
    try:
        return mod._import_aiolifx()
    except RuntimeError as exc:
        if "aiolifx" in str(exc) and isinstance(exc.__cause__, ModuleNotFoundError):
            if exc.__cause__.name == "_curses" and "curses" not in sys.modules:
                stub = types.ModuleType("curses")
                stub.color_content = None  # type: ignore[attr-defined]
                sys.modules["curses"] = stub
                added_stub = True
                return mod._import_aiolifx()
        raise
    finally:
        if added_stub:
            sys.modules.pop("curses", None)


def make_ddp_packet(
    payload: bytes,
    *,
    flags1: int = mod.DDP_FLAGS1_VER1 | mod.DDP_FLAGS1_PUSH,
    seq: int = 0,
    data_type: int = mod.DDP_TYPE_RGB | mod.DDP_SIZE_8BIT,
    dest_id: int = 1,
    offset: int = 0,
    timecode: int | None = None,
    declared_length: int | None = None,
) -> bytes:
    if timecode is not None:
        flags1 |= mod.DDP_FLAGS1_TIMECODE
    length = len(payload) if declared_length is None else declared_length
    header = struct.pack(">BBBBIH", flags1, seq, data_type, dest_id, offset, length)
    if timecode is not None:
        header += struct.pack(">I", timecode)
    return header + payload


class TestDDPPacketParsing(unittest.TestCase):
    def test_standard_rgb_packet(self) -> None:
        raw = make_ddp_packet(bytes([255, 0, 128]), seq=5, dest_id=1, offset=6)
        pkt = mod.parse_ddp_packet(raw)
        assert pkt is not None
        self.assertEqual(pkt.version, 1)
        self.assertEqual(pkt.sequence, 5)
        self.assertEqual(pkt.dest_id, 1)
        self.assertEqual(pkt.offset, 6)
        self.assertEqual(pkt.length, 3)
        self.assertEqual(pkt.payload, bytes([255, 0, 128]))
        self.assertTrue(pkt.is_push)
        self.assertFalse(pkt.is_query)
        self.assertFalse(pkt.has_timecode)
        self.assertEqual(pkt.pixel_format, "rgb")

    def test_timecode_header_skipped(self) -> None:
        raw = make_ddp_packet(bytes([10, 20, 30]), timecode=0x12345678)
        pkt = mod.parse_ddp_packet(raw)
        assert pkt is not None
        self.assertTrue(pkt.has_timecode)
        self.assertEqual(pkt.timecode, 0x12345678)
        self.assertEqual(pkt.payload, bytes([10, 20, 30]))

    def test_query_packet_without_payload(self) -> None:
        raw = make_ddp_packet(
            b"",
            flags1=mod.DDP_FLAGS1_VER1 | mod.DDP_FLAGS1_QUERY,
            dest_id=mod.DDP_ID_STATUS,
            declared_length=256,
        )
        pkt = mod.parse_ddp_packet(raw)
        assert pkt is not None
        self.assertTrue(pkt.is_query)
        self.assertEqual(pkt.dest_id, 251)
        self.assertEqual(pkt.length, 256)
        self.assertEqual(pkt.payload, b"")

    def test_invalid_version_and_truncated_rejected(self) -> None:
        bad_ver = make_ddp_packet(b"\x01\x02\x03", flags1=0x80)
        self.assertIsNone(mod.parse_ddp_packet(bad_ver))
        truncated = make_ddp_packet(b"\x01\x02", declared_length=3)
        self.assertIsNone(mod.parse_ddp_packet(truncated))
        self.assertIsNone(mod.parse_ddp_packet(b"short"))

    def test_data_type_detection(self) -> None:
        for dt, expected in (
            (0x00, "rgb"),
            (mod.DDP_TYPE_RGB | mod.DDP_SIZE_8BIT, "rgb"),
            (mod.DDP_TYPE_RGBW | mod.DDP_SIZE_8BIT, "rgbw"),
            (mod.DDP_TYPE_HSL | mod.DDP_SIZE_8BIT, "hsl"),
            (mod.DDP_TYPE_GRAY | mod.DDP_SIZE_8BIT, "gray"),
        ):
            pkt = mod.parse_ddp_packet(make_ddp_packet(b"\x00\x00\x00\x00", data_type=dt))
            assert pkt is not None
            self.assertEqual(pkt.pixel_format, expected)


class TestColorConversion(unittest.TestCase):
    def test_black_and_white_and_primary(self) -> None:
        self.assertEqual(mod.rgb_to_hsbk(0, 0, 0, kelvin=3500), (0, 0, 0, 3500))
        self.assertEqual(mod.rgb_to_hsbk(255, 255, 255, kelvin=4000), (0, 0, 65535, 4000))
        self.assertEqual(mod.rgb_to_hsbk(255, 0, 0, kelvin=3500), (0, 65535, 65535, 3500))
        g = mod.rgb_to_hsbk(0, 255, 0, kelvin=3500)
        self.assertAlmostEqual(g[0], 65535 / 3, delta=2)
        self.assertEqual(g[1], 65535)
        self.assertEqual(g[2], 65535)

    def test_brightness_scale_and_gamma(self) -> None:
        scaled = mod.rgb_to_hsbk(255, 255, 255, brightness_scale=0.5)
        self.assertAlmostEqual(scaled[2], 32768, delta=1)
        gamma = mod.rgb_to_hsbk(128, 128, 128, gamma=2.2)
        self.assertLess(gamma[2], 20000)

    def test_rgbw_blend(self) -> None:
        c = mod.rgbw_to_hsbk(255, 0, 0, 255, kelvin=3000)
        self.assertEqual(c[1], 0)
        self.assertEqual(c[2], 65535)
        self.assertEqual(c[3], 3000)


class TestProxyRouting(unittest.TestCase):
    def _build_proxy(self) -> tuple[mod.LIFXDDPProxy, MagicMock, MagicMock]:
        cfg = mod.ProxyConfig(
            max_fps=100.0,
            auto_power_on=True,
            lights=[
                mod.LightConfig(name="Bulb1", mac="aa:bb:cc:dd:ee:01", start_channel=1, mode="single"),
                mod.LightConfig(
                    name="Strip1",
                    mac="aa:bb:cc:dd:ee:02",
                    start_channel=4,
                    mode="multizone",
                    zones=3,
                ),
            ],
        )
        proxy = mod.LIFXDDPProxy(cfg)

        bulb1 = MagicMock()
        bulb1.power_level = 0
        proxy.targets[0].device = bulb1

        strip_calls: list[tuple[tuple, dict]] = []

        class FakeStrip:
            power_level = 65535

            def set_power(self, value, duration=0, rapid=False):
                pass

            def set_extended_color_zones(self, colors, colors_count, duration=0, apply=1, rapid=True):
                strip_calls.append(((colors, colors_count), {"duration": duration, "apply": apply, "rapid": rapid}))

        strip1 = FakeStrip()
        strip1.calls = strip_calls  # type: ignore[attr-defined]
        proxy.targets[1].device = strip1
        proxy.targets[1].is_multizone = True
        proxy.targets[1].supports_extended = True
        return proxy, bulb1, strip1

    def test_multipacket_assembly_and_flush(self) -> None:
        proxy, bulb1, strip1 = self._build_proxy()

        # Packet 1: Bulb1 (offset 0, no Push yet)
        p1 = make_ddp_packet(bytes([255, 0, 0]), flags1=mod.DDP_FLAGS1_VER1, seq=1, offset=0)
        proxy.handle_datagram(p1, ("192.168.1.10", 50000))
        proxy._stage_dirty_ids()
        # Flush not triggered by Push flag yet, so Bulb1 has not been sent.
        bulb1.set_color.assert_not_called()

        # Packet 2: Strip1 (offset 3, 3 pixels, Push set)
        p2 = make_ddp_packet(
            bytes([0, 255, 0, 0, 0, 255, 255, 255, 255]),
            flags1=mod.DDP_FLAGS1_VER1 | mod.DDP_FLAGS1_PUSH,
            seq=2,
            offset=3,
        )
        proxy.handle_datagram(p2, ("192.168.1.10", 50000))

        for t in proxy.targets:
            t.flush(10.0, 0.01)

        bulb1.set_power.assert_called_once_with(True, duration=0, rapid=True)
        bulb1.set_color.assert_called_once_with([0, 65535, 65535, 3500], duration=0, rapid=True)

        self.assertEqual(len(strip1.calls), 1)
        args, kwargs = strip1.calls[0]
        self.assertEqual(len(args[0]), 3)
        self.assertEqual(args[1], 3)
        self.assertEqual(kwargs["apply"], 1)
        self.assertTrue(kwargs["rapid"])

    def test_duplicate_sequence_dropped(self) -> None:
        proxy, bulb1, _ = self._build_proxy()
        pkt = make_ddp_packet(bytes([255, 0, 0]), seq=3, offset=0)
        proxy.handle_datagram(pkt, ("192.168.1.10", 50000))
        proxy.handle_datagram(pkt, ("192.168.1.10", 50000))
        self.assertEqual(proxy.stats_packets, 1)
        self.assertEqual(proxy.stats_dropped_dups, 1)

    def test_unmatched_offset_warns_rate_limited(self) -> None:
        proxy, _, _ = self._build_proxy()
        pkt1 = make_ddp_packet(bytes([255, 255, 255] * 4), seq=1, offset=3780)
        pkt2 = make_ddp_packet(bytes([255, 0, 0] * 4), seq=2, offset=3780)
        with self.assertLogs("lifx_ddp", level="WARNING") as cm:
            proxy.handle_datagram(pkt1, ("192.168.1.10", 50000))
            proxy.handle_datagram(pkt2, ("192.168.1.10", 50000))
        self.assertEqual(len(cm.output), 1)
        self.assertIn("offset=3780", cm.output[0])
        self.assertIn("channels 3781..3792", cm.output[0])
        self.assertIn("Keep Channel Numbers", cm.output[0])

    def test_self_heal_restores_power_and_color_after_external_off(self) -> None:
        cfg = mod.ProxyConfig(
            max_fps=100.0,
            auto_power_on=True,
            power_refresh_seconds=15.0,
            lights=[mod.LightConfig(name="Bulb1", mac="aa:bb:cc:dd:ee:01", start_channel=1, mode="single")],
        )
        proxy = mod.LIFXDDPProxy(cfg)
        target = proxy.targets[0]
        device = MagicMock()
        device.power_level = 65535
        target.device = device

        # First non-black frame ensures power is ON once even if power_level was cached as 65535.
        target.stage_colors([(0, 65535, 65535, 3500)])
        self.assertTrue(target.flush(10.0, 0.01))
        self.assertEqual(device.set_power.call_count, 1)
        device.set_power.assert_called_with(True, duration=0, rapid=True)
        device.set_color.assert_called_with([0, 65535, 65535, 3500], duration=0, rapid=True)

        # Simulate external power-off discovered by periodic get_power() poll.
        captured_callb = {}

        def fake_get_power(callb=None):
            captured_callb["fn"] = callb

        device.get_power.side_effect = fake_get_power
        self.assertTrue(target.request_power_refresh(30.0, 15.0))
        # Rate-limited: second call right after should not re-poll.
        self.assertFalse(target.request_power_refresh(31.0, 15.0))

        # Reply says bulb is OFF while cached frame is still non-black.
        resp = types.SimpleNamespace(power_level=0)
        captured_callb["fn"](device, resp)

        # Next flush must re-send BOTH set_power(True) AND the last color even with no new DDP frame.
        self.assertTrue(target.flush(32.0, 0.01))
        self.assertEqual(device.set_power.call_count, 2)
        self.assertEqual(device.set_color.call_count, 2)
        device.set_color.assert_called_with([0, 65535, 65535, 3500], duration=0, rapid=True)

    def test_self_heal_power_on_after_black_to_non_black(self) -> None:
        cfg = mod.ProxyConfig(
            max_fps=100.0,
            auto_power_on=True,
            lights=[mod.LightConfig(name="Bulb1", mac="aa:bb:cc:dd:ee:01", start_channel=1, mode="single")],
        )
        proxy = mod.LIFXDDPProxy(cfg)
        target = proxy.targets[0]
        device = MagicMock()
        device.power_level = 65535
        target.device = device

        target.stage_colors([(0, 65535, 65535, 3500)])
        target.flush(1.0, 0.01)
        self.assertEqual(device.set_power.call_count, 1)

        # Another non-black frame while staying active should NOT spam set_power.
        target.stage_colors([(21845, 65535, 65535, 3500)])
        target.flush(2.0, 0.01)
        self.assertEqual(device.set_power.call_count, 1)

        # Black frame then back to non-black should re-assert set_power(True) once.
        target.stage_colors([(0, 0, 0, 3500)])
        target.flush(3.0, 0.01)
        target.stage_colors([(43690, 65535, 65535, 3500)])
        target.flush(4.0, 0.01)
        self.assertEqual(device.set_power.call_count, 2)

    def test_status_query_reply(self) -> None:
        proxy, _, _ = self._build_proxy()
        transport = MagicMock()
        proxy._transport = transport

        q = make_ddp_packet(
            b"",
            flags1=mod.DDP_FLAGS1_VER1 | mod.DDP_FLAGS1_QUERY,
            dest_id=mod.DDP_ID_STATUS,
            seq=4,
        )
        proxy.handle_datagram(q, ("192.168.1.20", 4048))
        transport.sendto.assert_called_once()
        reply_bytes, dest = transport.sendto.call_args[0]
        self.assertEqual(dest, ("192.168.1.20", 4048))
        reply_pkt = mod.parse_ddp_packet(reply_bytes)
        assert reply_pkt is not None
        self.assertTrue(reply_pkt.is_reply)
        self.assertTrue(reply_pkt.is_push)
        self.assertEqual(reply_pkt.dest_id, mod.DDP_ID_STATUS)
        body = json.loads(reply_pkt.payload.decode("utf-8"))
        self.assertIn("status", body)
        self.assertEqual(body["status"]["man"], "lifx_ddp")

    def test_load_example_config(self) -> None:
        cfg = mod.load_config(str(Path(__file__).with_name("config.example.json")))
        self.assertEqual(cfg.port, 4048)
        self.assertEqual(len(cfg.lights), 3)
        self.assertEqual(cfg.lights[2].zones, 16)

    def test_discover_outputs_pure_valid_config_json(self) -> None:
        class FakeProduct:
            def __init__(self, multizone: bool, extended_multizone: bool) -> None:
                self.multizone = multizone
                self.extended_multizone = extended_multizone

        class FakeBulb:
            def __init__(self, mac: str, ip: str, label: str, product: int, zones_count: int = 1) -> None:
                self.mac_addr = mac
                self.ip_addr = ip
                self.label = label
                self.product = product
                self.zones_count = zones_count
                self.color_zones = None

            def get_version(self) -> None:
                pass

            def get_hostfirmware(self) -> None:
                pass

            def get_label(self) -> None:
                pass

            def get_extended_color_zones(self) -> None:
                pass

        class FakeDiscovery:
            def __init__(self, loop, parent, broadcast_ip=None) -> None:
                self.parent = parent

            def start(self) -> None:
                print("stray stdout noise from library")
                self.parent.register(FakeBulb("d0:73:d5:00:00:01", "192.168.1.101", "Porch", 27))
                self.parent.register(FakeBulb("d0:73:d5:00:00:02", "192.168.1.102", "Beam", 38, zones_count=16))

            def cleanup(self) -> None:
                pass

        fake_alix = types.SimpleNamespace(LifxDiscovery=FakeDiscovery)
        fake_products = {
            27: FakeProduct(False, False),
            38: FakeProduct(True, True),
        }

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            patch.object(mod, "_import_aiolifx", return_value=(fake_alix, None, fake_products, None)),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rc = asyncio.run(mod.run_discover_cli(0.01, "192.168.1.255"))

        self.assertEqual(rc, 0)
        self.assertIn("stray stdout noise", stderr_buf.getvalue())

        raw_json = stdout_buf.getvalue()
        doc = json.loads(raw_json)
        self.assertEqual(doc["discovery"]["broadcast_addr"], "192.168.1.255")
        self.assertEqual(len(doc["lights"]), 2)
        self.assertEqual(doc["lights"][0]["start_channel"], 1)
        self.assertEqual(doc["lights"][0]["mode"], "single")
        self.assertEqual(doc["lights"][1]["start_channel"], 4)
        self.assertEqual(doc["lights"][1]["mode"], "multizone")
        self.assertEqual(doc["lights"][1]["zones"], 16)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            tmp.write(raw_json)
            tmp_path = Path(tmp.name)
        try:
            loaded = mod.load_config(str(tmp_path))
            self.assertEqual(len(loaded.lights), 2)
            self.assertEqual(loaded.broadcast_addr, "192.168.1.255")
            self.assertEqual(loaded.lights[1].zones, 16)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_legacy_rle_color_zones(self) -> None:
        device = MagicMock()
        colors = [
            (0, 65535, 65535, 3500),
            (0, 65535, 65535, 3500),
            (21845, 65535, 65535, 3500),
        ]
        mod._call_set_color_zones_rle(device, colors, duration_ms=50)
        self.assertEqual(device.set_color_zones.call_count, 2)
        first = device.set_color_zones.call_args_list[0]
        second = device.set_color_zones.call_args_list[1]
        self.assertEqual(first.args[:2], (0, 1))
        self.assertEqual(first.kwargs["apply"], 0)
        self.assertEqual(second.args[:2], (2, 2))
        self.assertEqual(second.kwargs["apply"], 1)

    def test_extended_zones_index_first_signature(self) -> None:
        captured: dict = {}

        class FakeIndexFirstStrip:
            def set_extended_color_zones(self, index, colors, colors_count, duration=0, apply=1, rapid=False):
                captured.update(
                    index=index,
                    colors=colors,
                    colors_count=colors_count,
                    duration=duration,
                    apply=apply,
                    rapid=rapid,
                )

        device = FakeIndexFirstStrip()
        mod._call_set_extended_color_zones(device, [(0, 0, 65535, 3500)], duration_ms=25)
        self.assertEqual(captured["index"], 0)
        self.assertEqual(captured["colors_count"], 1)
        self.assertEqual(len(captured["colors"]), 1)
        self.assertEqual(captured["duration"], 25)
        self.assertEqual(captured["apply"], 1)
        self.assertTrue(captured["rapid"])


class TestAiolifxIntegration(unittest.TestCase):
    """Verify real aiolifx wire serialization, capabilities, and signatures."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.alix, cls.conn_cls, cls.products_dict, cls.ext_mz_cls = _import_real_aiolifx_for_tests()

    def test_detect_multizone_capabilities_from_products_dict(self) -> None:
        # Product 27 = A19 bulb, Product 38 = LIFX Beam (extended multizone)
        bulb = MagicMock(product=27)
        self.assertEqual(mod._detect_multizone_capabilities(bulb, self.products_dict), (False, False))

        beam_pid = next(
            pid for pid, p in self.products_dict.items() if p.multizone and p.extended_multizone
        )
        beam = MagicMock(product=beam_pid)
        self.assertEqual(mod._detect_multizone_capabilities(beam, self.products_dict), (True, True))

    def test_discovery_accepts_broadcast_ip_and_interval(self) -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            reg = mod.DiscoveryRegistry(lambda _b: None, lambda _b: None)
            disc = mod._create_discovery(
                self.alix, loop, reg, "192.168.1.255", discovery_interval=22.0
            )
            self.assertEqual(disc.broadcast_ip, "192.168.1.255")
            self.assertEqual(disc.discovery_interval, 22.0)

        asyncio.run(_run())

    def test_close_connection_calls_async_stop(self) -> None:
        conn = self.conn_cls("192.168.1.10", "d0:73:d5:00:00:01")
        transport = MagicMock()
        conn.transport = transport
        mod._close_connection(conn)
        transport.close.assert_called_once()

    def test_real_light_power_color_and_extended_zones_packets(self) -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            sent: list[bytes] = []

            class CaptureTransport:
                def sendto(self, data: bytes, _addr=None) -> None:
                    sent.append(bytes(data))

                def close(self) -> None:
                    pass

            light = self.alix.Light(loop, "d0:73:d5:00:00:01", "192.168.1.101")
            light.transport = CaptureTransport()
            light.power_level = 0
            light.product = 27

            cfg = mod.ProxyConfig(
                max_fps=100.0,
                auto_power_on=True,
                lights=[
                    mod.LightConfig(
                        name="RealBulb", mac="d0:73:d5:00:00:01", start_channel=1, mode="single"
                    ),
                ],
            )
            target = mod.LIFXTarget(cfg.lights[0], cfg, self.products_dict, self.ext_mz_cls)
            target.device = light
            target.stage_colors([(0, 65535, 65535, 3500)])
            self.assertTrue(target.flush(10.0, 0.0))
            await asyncio.sleep(0.02)

            # Packet 0: LightSetPower (msg type 117), payload power_level=65535 (ON!)
            # Packet 1: LightSetColor (msg type 102)
            self.assertGreaterEqual(len(sent), 2)
            msg_type_0 = struct.unpack_from("<H", sent[0], 32)[0]
            power_level = struct.unpack_from("<H", sent[0], 36)[0]
            msg_type_1 = struct.unpack_from("<H", sent[1], 32)[0]
            self.assertEqual(msg_type_0, 117)
            self.assertEqual(power_level, 65535)
            self.assertEqual(msg_type_1, 102)

            # Extended multizone: exactly 82 zones must produce 1 packet (no bogus empty segment).
            sent.clear()
            mz_colors_82 = [(0, 65535, 65535, 3500)] * 82
            mod._call_set_extended_color_zones(light, mz_colors_82, 0, msg_cls=self.ext_mz_cls)
            await asyncio.sleep(0.02)
            self.assertEqual(len(sent), 1)
            msg_type_mz, _ = struct.unpack_from("<HH", sent[0], 32)
            apply_byte, zone_idx, count_byte = struct.unpack_from("<BHB", sent[0], 40)
            self.assertEqual(msg_type_mz, 510)
            self.assertEqual((apply_byte, zone_idx, count_byte), (1, 0, 82))

            # Extended multizone: 100 zones splits atomically (apply=0 then apply=1).
            sent.clear()
            mz_colors_100 = [(21845, 65535, 65535, 3500)] * 100
            mod._call_set_extended_color_zones(light, mz_colors_100, 50, msg_cls=self.ext_mz_cls)
            await asyncio.sleep(0.02)
            self.assertEqual(len(sent), 2)
            seg0 = struct.unpack_from("<BHB", sent[0], 40)
            seg1 = struct.unpack_from("<BHB", sent[1], 40)
            self.assertEqual(seg0, (0, 0, 82))
            self.assertEqual(seg1, (1, 82, 18))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
