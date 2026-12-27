"""Offline unit tests for Kindle HA E-Ink Dashboard modules."""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BIN_DIR = os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin")
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import device_server  # noqa: E402
import eink_renderer  # noqa: E402
import gesture_engine  # noqa: E402
import ha_client  # noqa: E402
import i18n  # noqa: E402
import pattern_lock  # noqa: E402
import secret_store  # noqa: E402
import touch_dashboard  # noqa: E402


class SecretStoreTests(unittest.TestCase):
    """Tests for device-bound token encryption and migration."""

    def _write_usid(self, path: str, value: str) -> None:
        with open(path, "w", encoding="ascii") as fh:
            fh.write(value)

    def test_roundtrip_usid_plus_key_and_key_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "ha_dashboard.key")
            self._write_usid(usid_path, "G000123456789")
            encrypted = secret_store.encrypt_token(
                "eyJ-test", usid_path=usid_path, key_path=key_path
            )
            self.assertTrue(encrypted.startswith("enc:v1:usid+key:"))
            self.assertTrue(os.path.isfile(key_path))
            with open(key_path, "rb") as fh:
                self.assertEqual(len(fh.read()), 32)
            if os.name == "posix":
                self.assertEqual(os.stat(key_path).st_mode & 0o777, 0o600)
            self.assertEqual(
                secret_store.decrypt_token(encrypted, usid_path=usid_path, key_path=key_path),
                "eyJ-test",
            )

    def test_roundtrip_usid_only_without_key_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "missing", "ha_dashboard.key")
            self._write_usid(usid_path, "G000123456789")
            encrypted = secret_store.encrypt_token(
                "us-id-token", usid_path=usid_path, key_path=key_path
            )
            self.assertTrue(encrypted.startswith("enc:v1:usid:"))
            self.assertEqual(
                secret_store.decrypt_token(encrypted, usid_path=usid_path, key_path=key_path),
                "us-id-token",
            )

    def test_tampering_wrong_device_and_missing_key_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "ha_dashboard.key")
            self._write_usid(usid_path, "G000123456789")
            encrypted = secret_store.encrypt_token(
                "secret-token", usid_path=usid_path, key_path=key_path
            )
            prefix, ver, mode, b64 = encrypted.split(":", 3)
            raw_bytes = bytearray(base64.urlsafe_b64decode(b64.encode("ascii")))
            raw_bytes[-1] ^= 0x01
            tampered = f"{prefix}:{ver}:{mode}:{base64.urlsafe_b64encode(bytes(raw_bytes)).decode('ascii')}"
            with self.assertRaisesRegex(
                secret_store.SecretDecryptError, "MAC verification failed"
            ):
                secret_store.decrypt_token(tampered, usid_path=usid_path, key_path=key_path)

            other_usid = os.path.join(tmp, "other-usid")
            self._write_usid(other_usid, "G999999999999")
            with self.assertRaises(secret_store.SecretDecryptError):
                secret_store.decrypt_token(encrypted, usid_path=other_usid, key_path=key_path)

            os.unlink(key_path)
            with self.assertRaises(secret_store.SecretDecryptError):
                secret_store.decrypt_token(encrypted, usid_path=usid_path, key_path=key_path)

    def test_profile_cache_decrypts_once_and_invalidates_on_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "ha_dashboard.key")
            profiles_path = os.path.join(tmp, "ha_profiles.json")
            self._write_usid(usid_path, "G000123456789")
            profiles = {
                "192.168.1.10": {
                    "url": "http://192.168.1.10:8123",
                    "token": "cached-token",
                    "dashboard_path": "kindle-dashboard",
                }
            }
            with mock.patch.object(secret_store, "USID_PATH", usid_path), mock.patch.object(
                secret_store, "LOCAL_KEY_PATH", key_path
            ):
                common.save_ha_profiles(profiles, profiles_path)
                with mock.patch.object(
                    secret_store, "decrypt_token", wraps=secret_store.decrypt_token
                ) as decrypt:
                    first = common.load_ha_profiles(profiles_path)
                    first["192.168.1.10"]["token"] = "mutated"
                    second = common.load_ha_profiles(profiles_path)
                    self.assertEqual(decrypt.call_count, 1)
                    self.assertEqual(second["192.168.1.10"]["token"], "cached-token")
                common.save_ha_profiles(profiles, profiles_path)
                refreshed = common.load_ha_profiles(profiles_path)
                self.assertEqual(refreshed["192.168.1.10"]["token"], "cached-token")
                os.unlink(key_path)
                self.assertNotEqual(
                    common.load_ha_profiles(profiles_path)["192.168.1.10"]["token"],
                    "cached-token",
                )
                os.unlink(profiles_path)
                self.assertEqual(common.load_ha_profiles(profiles_path), {})

    def test_fallback_without_hardware_id_keeps_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            encrypted = secret_store.encrypt_token(
                "plain-fallback",
                usid_path=os.path.join(tmp, "missing-usid"),
                key_path=os.path.join(tmp, "ha_dashboard.key"),
            )
            self.assertEqual(encrypted, "plain-fallback")

    def test_common_integration_profiles_migration_and_corruption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "ha_dashboard.key")
            cfg_path = os.path.join(tmp, "config.sh")
            profiles_path = os.path.join(tmp, "ha_profiles.json")
            self._write_usid(usid_path, "G000123456789")

            with mock.patch.object(secret_store, "USID_PATH", usid_path), mock.patch.object(
                secret_store, "LOCAL_KEY_PATH", key_path
            ):
                common.update_config_values({"HA_TOKEN": "eyJ..."}, cfg_path=cfg_path)
                with open(cfg_path, "r", encoding="utf-8") as fh:
                    cfg_text = fh.read()
                self.assertIn("enc:v1:usid+key:", cfg_text)
                self.assertEqual(common.parse_config(cfg_path)["HA_TOKEN"], "eyJ...")

                profiles = {
                    "192.168.1.10": {
                        "url": "http://192.168.1.10:8123",
                        "token": "profile-token",
                        "dashboard_path": "kindle-dashboard",
                    }
                }
                common.save_ha_profiles(profiles, profiles_path)
                self.assertEqual(profiles["192.168.1.10"]["token"], "profile-token")
                with open(profiles_path, "r", encoding="utf-8") as fh:
                    disk_profiles = json.load(fh)
                self.assertTrue(
                    disk_profiles["192.168.1.10"]["token"].startswith("enc:v1:")
                )
                self.assertEqual(
                    common.load_ha_profiles(profiles_path)["192.168.1.10"]["token"],
                    "profile-token",
                )

                with open(cfg_path, "w", encoding="utf-8") as fh:
                    fh.write('HA_TOKEN="plain-migrate"\n')
                with open(profiles_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "192.168.1.10": {
                                "url": "http://192.168.1.10:8123",
                                "token": "profile-migrate",
                                "dashboard_path": "kindle-dashboard",
                            }
                        },
                        fh,
                    )
                self.assertTrue(
                    common.migrate_plaintext_secrets(cfg_path, profiles_path)
                )
                self.assertFalse(
                    common.migrate_plaintext_secrets(cfg_path, profiles_path)
                )
                self.assertEqual(common.parse_config(cfg_path)["HA_TOKEN"], "plain-migrate")
                self.assertEqual(
                    common.load_ha_profiles(profiles_path)["192.168.1.10"]["token"],
                    "profile-migrate",
                )

                with open(cfg_path, "w", encoding="utf-8") as fh:
                    fh.write('HA_TOKEN="enc:v1:usid+key:AAAA-BAD"\n')
                self.assertEqual(common.parse_config(cfg_path)["HA_TOKEN"], "")


class TestCommon(unittest.TestCase):
    """Tests for shared configuration parsing and atomic file helpers."""

    def test_read_battery_info_prefers_sysfs_without_subprocesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "battery")
            os.makedirs(base)
            values = {
                "capacity": "87",
                "voltage_now": "4050000",
                "current_now": "-8000",
                "charge_now": "1250000",
                "temp": "77",
                "cycle_count": "12",
            }
            for name, value in values.items():
                with open(os.path.join(base, name), "w", encoding="ascii") as fh:
                    fh.write(value)
            with mock.patch.object(common, "run_cmd", side_effect=AssertionError("gasgauge subprocess used")):
                info = common.read_battery_info(os.path.join(tmp, "*"))
            self.assertEqual(info["pct"], 87)
            self.assertEqual(info["mv"], 4050)
            self.assertEqual(info["ma"], -8)
            self.assertEqual(info["mah"], 1250)
            self.assertEqual(info["cycles"], 12)
            self.assertEqual(info["temp_c"], 25.0)

    def test_parse_config_and_probe_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    '# comment line\n'
                    'HA_URL=""\n'
                    'HA_PROBE_URL="http://10.0.0.5:8123/"\n'
                    "REFRESH_INTERVAL_SEC=120\n"
                    "HA_DASHBOARD_PATH='my-kindle'\n"
                )
            cfg = common.parse_config(cfg_path)
            self.assertEqual(cfg["HA_PROBE_URL"], "http://10.0.0.5:8123/")
            self.assertEqual(cfg["HA_URL"], "http://10.0.0.5:8123")
            self.assertEqual(cfg["REFRESH_INTERVAL_SEC"], "120")
            self.assertEqual(cfg["HA_DASHBOARD_PATH"], "my-kindle")

    def test_atomic_write_text_and_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            txt_path = os.path.join(tmp, "data.json")
            bin_path = os.path.join(tmp, "img.png")

            common.atomic_write_text(txt_path, '{"ok": true}')
            common.atomic_write_bytes(bin_path, b"\x89PNG\r\n\x1a\n")

            with open(txt_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), '{"ok": true}')
            with open(bin_path, "rb") as fh:
                self.assertEqual(fh.read(), b"\x89PNG\r\n\x1a\n")

            leftovers = [f for f in os.listdir(tmp) if ".tmp." in f]
            self.assertEqual(leftovers, [])

    def test_update_config_values_preserves_token_and_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    "# Kommentar\n"
                    'HA_TOKEN="secret_keep_me"\n'
                    'HA_DASHBOARD_PATH="kindle-dashboard"\n'
                    "REFRESH_INTERVAL_SEC=300\n"
                )
            common.update_config_values(
                {"REFRESH_INTERVAL_SEC": "120", "HA_DASHBOARD_PATH": "new-dash", "API_PORT": "8099"},
                cfg_path=cfg_path,
            )
            parsed = common.parse_config(cfg_path)
            self.assertEqual(parsed["HA_TOKEN"], "secret_keep_me")
            self.assertEqual(parsed["REFRESH_INTERVAL_SEC"], "120")
            self.assertEqual(parsed["HA_DASHBOARD_PATH"], "new-dash")
            self.assertEqual(parsed["API_PORT"], "8099")
            with open(cfg_path, "r", encoding="utf-8") as fh:
                raw = fh.read()
            self.assertIn("# Kommentar", raw)
            self.assertIn("HA_DASHBOARD_PATH='new-dash'", raw)

            with self.assertRaises(ValueError):
                common.update_config_values({"HA_DASHBOARD_PATH": "$(id)"}, cfg_path=cfg_path)
            with self.assertRaises(ValueError):
                common.update_config_values({"HA_URL": "http://x\nrm -rf /"}, cfg_path=cfg_path)

    def test_validate_dashboard_path(self) -> None:
        self.assertEqual(common.validate_dashboard_path("kindle-dashboard"), "kindle-dashboard")
        self.assertEqual(common.validate_dashboard_path("default"), "default")
        self.assertEqual(common.validate_dashboard_path("my_view-2"), "my_view-2")
        for bad in ("", "  ", "$(id)", "`id`", "a;b", "a/b", "a b", "x" * 65):
            with self.assertRaises(ValueError):
                common.validate_dashboard_path(bad)

    def test_parse_fbink_eval_and_touch_scaling(self) -> None:
        pw2 = "viewWidth=758;viewHeight=1024;DPI=212;deviceName='PaperWhite 2';deviceCodename='Pinot';"
        pw3 = "viewWidth=1072;viewHeight=1448;DPI=300;deviceName='PaperWhite 3';deviceCodename='Muscat';"
        oasis = "viewWidth=1264;viewHeight=1680;DPI=300;deviceName='Oasis 3';deviceCodename='Stork';"

        for raw, exp_w, exp_h, exp_name in (
            (pw2, 758, 1024, "PaperWhite 2"),
            (pw3, 1072, 1448, "PaperWhite 3"),
            (oasis, 1264, 1680, "Oasis 3"),
        ):
            ev = common.parse_fbink_eval(raw)
            self.assertEqual(int(ev["viewWidth"]), exp_w)
            self.assertEqual(int(ev["viewHeight"]), exp_h)
            self.assertEqual(ev["deviceName"], exp_name)

        # Override from config takes precedence
        disp = common.detect_display_info(fbink_bin="/nonexistent/fbink", cfg={"SCREEN_WIDTH": "1072", "SCREEN_HEIGHT": "1448"})
        self.assertEqual((disp["width"], disp["height"]), (1072, 1448))

        # 1:1 scaling on PW2
        self.assertEqual(common.scale_touch_point(320, 512, (0, 757, 0, 1023), 758, 1024), (320, 512))
        # Normalized 0..4095 touchscreen scaled onto 1072x1448
        self.assertEqual(common.scale_touch_point(0, 0, (0, 4095, 0, 4095), 1072, 1448), (0, 0))
        self.assertEqual(common.scale_touch_point(4095, 4095, (0, 4095, 0, 4095), 1072, 1448), (1071, 1447))
        mx, my = common.scale_touch_point(2048, 2048, (0, 4095, 0, 4095), 1072, 1448)
        self.assertTrue(534 <= mx <= 537 and 722 <= my <= 725)


class TestDeviceServer(unittest.TestCase):
    """Tests for mDNS packet encoding/query parsing and HTTP Device API."""

    def test_mdns_response_and_query_parser(self) -> None:
        pkt = device_server.build_mdns_response(
            ip="192.0.2.58",
            port=8099,
            txt_kv={"id": "TEST0001", "path": "/api/status"},
            instance_fqdn="Kindle-TEST0001._kindle-ha._tcp.local.",
            host_fqdn="kindle-test0001.local.",
            ttl=120,
        )
        _txid, flags, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", pkt[:12])
        self.assertEqual(flags, 0x8400)
        self.assertEqual(qdcount, 0)
        self.assertEqual(ancount, 5)
        self.assertEqual((nscount, arcount), (0, 0))
        self.assertIn(b"_kindle-ha", pkt)
        self.assertIn(socket.inet_aton("192.0.2.58"), pkt)

        query_pkt = (
            struct.pack("!HHHHHH", 0, 0x0000, 1, 0, 0, 0)
            + device_server._encode_dns_name("_kindle-ha._tcp.local.")
            + struct.pack("!HH", 12, 1)
        )
        queries = device_server.parse_mdns_queries(query_pkt)
        self.assertEqual(queries, [("_kindle-ha._tcp.local.", 12)])
        self.assertEqual(device_server.parse_mdns_queries(pkt), [])

    def test_http_api_status_control_and_auth(self) -> None:
        state = {"device_id": "TEST0001", "frontlight": 12}

        def get_status() -> dict:
            return dict(state)

        def dispatch(cmd: dict) -> dict:
            if cmd.get("action") == "set_frontlight":
                state["frontlight"] = int(cmd["level"])
            return {"ok": True, "status": dict(state)}

        srv = device_server.KindleApiServer(
            port=0,
            get_status_cb=get_status,
            dispatch_cmd_cb=dispatch,
            api_token="topsecret",
            host="127.0.0.1",
        )
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(f"{base}/api/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["device_id"], "TEST0001")

            req_unauth = urllib.request.Request(
                f"{base}/api/control",
                data=json.dumps({"action": "set_frontlight", "level": 6}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_unauth, timeout=3)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            req_ok = urllib.request.Request(
                f"{base}/api/control",
                data=json.dumps({"action": "set_frontlight", "level": 6}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer topsecret",
                },
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res["ok"])
                self.assertEqual(res["status"]["frontlight"], 6)
        finally:
            srv.stop()


class TestHaClient(unittest.TestCase):
    """Tests for HA client helpers and RFC-6455 frame roundtrip."""

    def test_fetch_entity_state_uses_quoted_single_entity_endpoint(self) -> None:
        response = mock.Mock()
        response.status_code = 200
        response.raise_for_status = mock.Mock()
        response.json.return_value = {"entity_id": "light.desk", "state": "on"}
        with mock.patch.object(ha_client._SESSION, "get", return_value=response) as get:
            state = ha_client.fetch_entity_state("http://ha.local:8123", "token", "light.desk")
        self.assertEqual(state["state"], "on")
        self.assertIn("/api/states/light.desk", get.call_args.args[0])

        missing = mock.Mock(status_code=404)
        with mock.patch.object(ha_client._SESSION, "get", return_value=missing):
            self.assertIsNone(
                ha_client.fetch_entity_state("http://ha.local:8123", "token", "light.missing")
            )

    def test_downsample_keeps_endpoints(self) -> None:
        pts = [(float(i), float(i * 2)) for i in range(250)]
        reduced = ha_client._downsample(pts, max_points=50)
        self.assertEqual(len(reduced), 50)
        self.assertEqual(reduced[0], pts[0])
        self.assertEqual(reduced[-1], pts[-1])
        self.assertEqual(ha_client._downsample(pts[:10], max_points=50), pts[:10])

    def test_parse_iso_epoch(self) -> None:
        ep = ha_client._parse_iso_epoch("2026-12-11T12:00:00Z")
        self.assertIsNotNone(ep)
        self.assertAlmostEqual(ep or 0.0, 1796990400.0, places=1)
        self.assertIsNone(ha_client._parse_iso_epoch("not-a-timestamp"))
        self.assertIsNone(ha_client._parse_iso_epoch(""))

    def test_websocket_send_recv_roundtrip(self) -> None:
        s1, s2 = socket.socketpair()
        try:
            payload = '{"id": 1, "type": "lovelace/config", "msg": "äöü"}'
            ha_client._ws_send_text(s1, payload)
            recv_buf = bytearray()
            received = ha_client._ws_recv_message(s2, recv_buf)
            self.assertEqual(received, payload)
        finally:
            s1.close()
            s2.close()

    def test_resolve_and_fetch_image_auth_and_size_limit(self) -> None:
        url, is_ha = ha_client.resolve_image_url("http://192.168.1.10:8123", "/api/camera_proxy/camera.sat?token=abc")
        self.assertEqual(url, "http://192.168.1.10:8123/api/camera_proxy/camera.sat?token=abc")
        self.assertTrue(is_ha)

        ext_url, ext_is_ha = ha_client.resolve_image_url("http://192.168.1.10:8123", "http://192.168.1.2:8000/satellite.png")
        self.assertEqual(ext_url, "http://192.168.1.2:8000/satellite.png")
        self.assertFalse(ext_is_ha)

        same_url, same_is_ha = ha_client.resolve_image_url("http://192.168.1.10:8123", "http://192.168.1.10:8123/local/a.png")
        self.assertEqual(same_url, "http://192.168.1.10:8123/local/a.png")
        self.assertTrue(same_is_ha)

        self.assertEqual(ha_client.resolve_image_url("http://192.168.1.10:8123", "media-source://foo"), ("", False))

        # HA-origin request sends Bearer token; external request does not
        resp_ha = mock.Mock(headers={"Content-Length": "4"})
        resp_ha.raise_for_status = mock.Mock()
        resp_ha.iter_content.return_value = [b"\x89PNG"]
        with mock.patch.object(ha_client._SESSION, "get", return_value=resp_ha) as get_ha:
            data = ha_client.fetch_image("http://192.168.1.10:8123", "secret-token", "/local/sat.png")
        self.assertEqual(data, b"\x89PNG")
        self.assertEqual(get_ha.call_args.kwargs["headers"].get("Authorization"), "Bearer secret-token")

        resp_ext = mock.Mock(headers={"Content-Length": "4"})
        resp_ext.raise_for_status = mock.Mock()
        resp_ext.iter_content.return_value = [b"\x89PNG"]
        with mock.patch.object(ha_client._SESSION, "get", return_value=resp_ext) as get_ext:
            data2 = ha_client.fetch_image("http://192.168.1.10:8123", "secret-token", "http://192.168.1.2:8000/satellite.png")
        self.assertEqual(data2, b"\x89PNG")
        self.assertNotIn("Authorization", get_ext.call_args.kwargs["headers"])

        # Oversized image is rejected
        resp_big = mock.Mock(headers={})
        resp_big.raise_for_status = mock.Mock()
        resp_big.iter_content.return_value = [b"x" * 64, b"y" * 64]
        with mock.patch.object(ha_client._SESSION, "get", return_value=resp_big):
            with self.assertRaises(ValueError):
                ha_client.fetch_image("http://192.168.1.10:8123", "secret-token", "/local/huge.png", max_bytes=100)


class TestEinkRenderer(unittest.TestCase):
    """Tests for state formatting, chart keys, and E-Ink rendering."""

    def test_format_num_and_state(self) -> None:
        self.assertEqual(eink_renderer.format_num(21.4, "°C"), "21.4 °C")
        self.assertEqual(eink_renderer.format_num(2.5, "kW"), "2.5 kW")
        self.assertEqual(eink_renderer.format_state("light.flur", {"state": "on", "attributes": {}}), "ON")
        self.assertEqual(eink_renderer.format_state("light.flur", {"state": "on", "attributes": {}}, lang="de"), "AN")
        self.assertEqual(
            eink_renderer.format_state(
                "weather.home", {"state": "cloudy", "attributes": {"temperature": 7.42}}
            ),
            "Cloudy · 7.4 °C",
        )
        self.assertEqual(
            eink_renderer.format_state(
                "weather.home", {"state": "cloudy", "attributes": {"temperature": 7.42}}, lang="de"
            ),
            "Bewölkt · 7.4 °C",
        )
        self.assertEqual(
            eink_renderer.format_state(
                "climate.wohnzimmer",
                {"state": "heat", "attributes": {"current_temperature": 20.5, "temperature": 21.5}},
            ),
            "20.5 -> 21.5 °C",
        )

    def test_chart_key_and_end_to_end_render(self) -> None:
        now = time.time()
        view = {
            "title": "Testansicht",
            "cards": [
                {"type": "sensor", "graph": "line", "entity": "sensor.temp_a", "hours_to_show": 6},
                {
                    "type": "history-graph",
                    "hours_to_show": 48,
                    "entities": [{"entity": "sensor.temp_b", "name": "Büro"}],
                },
            ],
        }
        charts = eink_renderer.collect_view_chart_entities(view)
        self.assertEqual([c[0] for c in charts], ["sensor.temp_a", "chart_1"])
        self.assertEqual([c[1] for c in charts], [6, 48])

        renderer = eink_renderer.EinkDashboardRenderer()
        states = {
            "sensor.temp_a": {"state": "21.3", "attributes": {"unit_of_measurement": "°C", "friendly_name": "Wohnzimmer"}},
            "sensor.temp_b": {"state": "19.8", "attributes": {"unit_of_measurement": "°C", "friendly_name": "Büro"}},
        }
        history = {
            "sensor.temp_a": [(now - 3600, 20.8), (now, 21.3)],
            "sensor.temp_b": [(now - 7200, 19.2), (now, 19.8)],
        }

        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "out.png")
            hit_boxes = renderer.render_view(
                out_path=out_png,
                views=[view],
                view_idx=0,
                states=states,
                history_map=history,
                chart_hours_overrides={},
                telemetry={"batt": "80%", "fl": 4},
                last_action="Unit-Test",
                ha_sync_str="12:00:00",
            )
            self.assertTrue(os.path.exists(out_png))
            with Image.open(out_png) as im:
                self.assertEqual(im.size, (eink_renderer.WIDTH, eink_renderer.HEIGHT))
                self.assertEqual(im.mode, "L")

            chart_hits = [payload for kind, _rect, payload in hit_boxes if kind == "chart_hours"]
            self.assertEqual(chart_hits, [c[0] for c in charts])

    def test_multi_resolution_renderer_smoke(self) -> None:
        now = time.time()
        view = {
            "title": "Räume",
            "cards": [
                {"type": "tile", "entity": "light.flur"},
                {"type": "gauge", "entity": "sensor.cop", "min": 0, "max": 6},
                {"type": "history-graph", "title": "Temp", "entities": ["sensor.temp_a"]},
            ],
        }
        states = {
            "light.flur": {"state": "on", "attributes": {"friendly_name": "Flur"}},
            "sensor.cop": {"state": "4.2", "attributes": {"friendly_name": "COP"}},
            "sensor.temp_a": {"state": "21.0", "attributes": {"unit_of_measurement": "°C"}},
        }
        history = {"sensor.temp_a": [(now - 3600, 20.5), (now, 21.0)]}
        with tempfile.TemporaryDirectory() as tmp:
            for w, h in ((600, 800), (758, 1024), (1072, 1448), (1264, 1680)):
                r = eink_renderer.EinkDashboardRenderer(width=w, height=h)
                out_png = os.path.join(tmp, f"page_{w}x{h}.png")
                hits = r.render_view(out_png, [view], 0, states, history, {}, {"batt": "85%", "fl": 10}, "OK", "12:00:00")
                with Image.open(out_png) as im:
                    self.assertEqual(im.size, (w, h))
                    self.assertEqual(im.mode, "L")
                for _kind, (x0, y0, x1, y1), _payload in hits:
                    self.assertTrue(0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h)

    def test_hidden_controls_expands_chart_and_tiles_into_freed_space(self) -> None:
        now = time.time()
        chart_view = {
            "title": "Overview",
            "cards": [
                {"type": "heading", "heading": "Status"},
                {"type": "tile", "entity": "light.flur"},
                {"type": "tile", "entity": "light.kueche"},
                {"type": "history-graph", "title": "Temp", "entities": ["sensor.temp_a"]},
            ],
        }
        tiles_view = {
            "title": "Lights",
            "cards": [{"type": "heading", "heading": "Lamps"}]
            + [{"type": "tile", "entity": f"light.l{i}"} for i in range(8)],
        }
        states = {
            "light.flur": {"state": "on", "attributes": {"friendly_name": "Hall"}},
            "light.kueche": {"state": "off", "attributes": {"friendly_name": "Kitchen"}},
            "sensor.temp_a": {"state": "21.0", "attributes": {"unit_of_measurement": "°C"}},
        }
        for i in range(8):
            states[f"light.l{i}"] = {"state": "off", "attributes": {"friendly_name": f"Lamp {i}"}}
        history = {"sensor.temp_a": [(now - 3600, 20.5), (now, 21.0)]}

        renderer = eink_renderer.EinkDashboardRenderer()
        with tempfile.TemporaryDirectory() as tmp:
            hits_shown = renderer.render_view(
                os.path.join(tmp, "chart_shown.png"),
                [chart_view],
                0,
                states,
                history,
                {},
                {"batt": "85%", "fl": 8},
                "OK",
                "12:00:00",
                show_controls=True,
            )
            hits_hidden = renderer.render_view(
                os.path.join(tmp, "chart_hidden.png"),
                [chart_view],
                0,
                states,
                history,
                {},
                {"batt": "85%", "fl": 8},
                "OK",
                "12:00:00",
                show_controls=False,
            )
            chart_rect_shown = [rect for kind, rect, _p in hits_shown if kind == "chart_hours"][0]
            chart_rect_hidden = [rect for kind, rect, _p in hits_hidden if kind == "chart_hours"][0]
            shown_h = chart_rect_shown[3] - chart_rect_shown[1]
            hidden_h = chart_rect_hidden[3] - chart_rect_hidden[1]
            self.assertGreater(hidden_h, shown_h + 70)

            hits_tiles = renderer.render_view(
                os.path.join(tmp, "tiles_hidden.png"),
                [tiles_view],
                0,
                states,
                {},
                {},
                {"batt": "85%", "fl": 8},
                "OK",
                "12:00:00",
                show_controls=False,
            )
            tile_rects = [rect for kind, rect, _p in hits_tiles if kind == "entity_toggle"]
            self.assertEqual(len(tile_rects), 8)
            for x0, y0, x1, y1 in tile_rects:
                self.assertGreater(y1 - y0, 84)
                self.assertTrue(0 <= x0 < x1 <= eink_renderer.WIDTH and 0 <= y0 < y1 <= eink_renderer.HEIGHT)

    def test_picture_and_picture_entity_render_grayscale(self) -> None:
        renderer = eink_renderer.EinkDashboardRenderer()
        # Create a dark RGB PNG and a semi-transparent RGBA PNG
        buf_rgb = io.BytesIO()
        Image.new("RGB", (320, 180), (40, 80, 120)).save(buf_rgb, format="PNG")
        rgb_bytes = buf_rgb.getvalue()

        buf_rgba = io.BytesIO()
        rgba_img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        rgba_img.paste((20, 20, 20, 255), (40, 40, 160, 160))
        rgba_img.save(buf_rgba, format="PNG")
        rgba_bytes = buf_rgba.getvalue()

        states = {
            "camera.satellite": {
                "state": "idle",
                "attributes": {
                    "friendly_name": "Satellite",
                    "entity_picture": "/api/camera_proxy/camera.satellite?token=tok1",
                },
            },
            "light.porch": {
                "state": "on",
                "attributes": {"friendly_name": "Porch"},
            },
        }
        view = {
            "title": "Media",
            "cards": [
                {
                    "type": "picture",
                    "title": "External Feed",
                    "image": "http://192.168.1.2:8000/satellite.png",
                    "fit_mode": "contain",
                },
                {
                    "type": "picture-entity",
                    "entity": "camera.satellite",
                    "show_name": True,
                    "show_state": True,
                },
                {
                    "type": "picture-entity",
                    "entity": "light.porch",
                    "state_image": {"on": "/local/porch_on.png", "off": "/local/porch_off.png"},
                },
            ],
        }
        urls = eink_renderer.collect_view_picture_urls(view, states)
        self.assertEqual(
            urls,
            [
                "http://192.168.1.2:8000/satellite.png",
                "/api/camera_proxy/camera.satellite?token=tok1",
                "/local/porch_on.png",
            ],
        )

        images_map = {
            "http://192.168.1.2:8000/satellite.png": rgb_bytes,
            "/api/camera_proxy/camera.satellite?token=tok1": rgba_bytes,
            "/local/porch_on.png": b"not-a-valid-image",
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "pics.png")
            hits = renderer.render_view(
                out_png,
                [view],
                0,
                states,
                {},
                {},
                {"batt": "90%", "fl": 10},
                "OK",
                "12:00:00",
                images_map=images_map,
            )
            with Image.open(out_png) as out_im:
                self.assertEqual(out_im.mode, "L")
                self.assertEqual(out_im.size, (eink_renderer.WIDTH, eink_renderer.HEIGHT))
                # Verify dark grayscale pixels from the pasted RGB image appear in the first picture card area
                crop = out_im.crop((100, 175, 650, 320))
                lo, _hi = crop.getextrema()
                self.assertLess(lo, 100)

            # Toggle hit-box should exist for light.porch, not for camera.satellite
            toggled = [payload for kind, _rect, payload in hits if kind == "entity_toggle"]
            self.assertEqual(toggled, ["light.porch"])

    def test_prepare_grayscale_image_defensive_limits_and_alpha(self) -> None:
        # 1. Pixel-count guard rejects oversized images before pixel decode
        buf_big = io.BytesIO()
        Image.new("RGB", (200, 150), (10, 20, 30)).save(buf_big, format="PNG")
        with self.assertRaises(ValueError):
            eink_renderer._prepare_grayscale_image(buf_big.getvalue(), 100, 100, max_pixels=10_000)

        # 2. Alpha compositing onto white via LA produces expected mid-gray (50% black on white ~= 127)
        buf_rgba = io.BytesIO()
        Image.new("RGBA", (80, 60), (0, 0, 0, 128)).save(buf_rgba, format="PNG")
        with eink_renderer._prepare_grayscale_image(buf_rgba.getvalue(), 40, 30, fit_mode="contain") as pic:
            self.assertEqual(pic.mode, "L")
            self.assertEqual(pic.size, (40, 30))
            val = pic.getpixel((20, 15))
            self.assertTrue(120 <= val <= 135, f"expected ~127, got {val}")

        # 3. JPEG draft() path and cover/fill modes produce bounded 'L' output
        buf_jpg = io.BytesIO()
        Image.new("RGB", (640, 480), (60, 60, 60)).save(buf_jpg, format="JPEG")
        with eink_renderer._prepare_grayscale_image(buf_jpg.getvalue(), 120, 100, fit_mode="cover") as pic:
            self.assertEqual(pic.mode, "L")
            self.assertEqual(pic.size, (120, 100))
        with eink_renderer._prepare_grayscale_image(buf_jpg.getvalue(), 120, 100, fit_mode="fill") as pic:
            self.assertEqual(pic.mode, "L")
            self.assertEqual(pic.size, (120, 100))

    def test_horizontal_stack_grid_and_glance_layout(self) -> None:
        now = time.time()
        renderer = eink_renderer.EinkDashboardRenderer()
        buf_sat = io.BytesIO()
        Image.new("RGB", (320, 200), (50, 70, 90)).save(buf_sat, format="PNG")
        sat_bytes = buf_sat.getvalue()

        states = {
            "sensor.temp": {"state": "32", "attributes": {"unit_of_measurement": "°F", "friendly_name": "Temp"}},
            "sensor.sky": {"state": "Clear Night", "attributes": {"friendly_name": "Sky"}},
            "sensor.hum": {"state": "63", "attributes": {"unit_of_measurement": "%", "friendly_name": "Humidity"}},
            "light.porch": {"state": "on", "attributes": {"friendly_name": "Porch"}},
            "sensor.next6": {"state": "3 AM · 31° · Clear Night", "attributes": {"friendly_name": "+6 Hours"}},
            "camera.sat": {
                "state": "idle",
                "attributes": {"friendly_name": "GEO-19 Sat", "entity_picture": "/api/camera_proxy/camera.sat"},
            },
            "sensor.day1": {"state": "Sun · 44°/26° · Sunny", "attributes": {"friendly_name": "Today"}},
            "sensor.day2": {"state": "Mon · 49°/40° · Partly Cloudy", "attributes": {"friendly_name": "Tomorrow"}},
            "light.hall": {"state": "off", "attributes": {"friendly_name": "Hall"}},
        }
        history = {"sensor.temp": [(now - 3600, 34.0), (now, 32.0)]}
        view = {
            "title": "Weather",
            "cards": [
                {
                    "type": "glance",
                    "title": "Current Weather",
                    "columns": 4,
                    "entities": [
                        {"entity": "sensor.temp", "name": "Temp"},
                        {"entity": "sensor.sky", "name": "Sky"},
                        {"entity": "sensor.hum", "name": "Humidity"},
                        {"entity": "light.porch", "name": "Porch"},
                    ],
                },
                {
                    "type": "sensor",
                    "entity": "sensor.temp",
                    "graph": "line",
                    "hours_to_show": 24,
                    "name": "Temperature Trend",
                },
                {
                    "type": "horizontal-stack",
                    "cards": [
                        {
                            "type": "entities",
                            "title": "Next 18 Hours",
                            "entities": [
                                {"entity": "sensor.next6", "name": "+6 Hours"},
                                {"entity": "light.hall", "name": "Hall"},
                            ],
                        },
                        {
                            "type": "picture-entity",
                            "entity": "camera.sat",
                            "name": "GEO-19 Sat",
                            "show_name": True,
                            "show_state": False,
                        },
                    ],
                },
                {
                    "type": "entities",
                    "title": "5-Day Forecast",
                    "entities": [
                        {"entity": "sensor.day1", "name": "Today"},
                        {"entity": "sensor.day2", "name": "Tomorrow"},
                    ],
                },
            ],
        }

        self.assertEqual(eink_renderer.collect_view_picture_urls(view, states), ["/api/camera_proxy/camera.sat"])
        charts = eink_renderer.collect_view_chart_entities(view)
        self.assertEqual([c[0] for c in charts], ["Temperature Trend"])

        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "weather_2col.png")
            hits = renderer.render_view(
                out_png,
                [view],
                0,
                states,
                history,
                {},
                {"batt": "95%", "fl": 0},
                "OK",
                "21:40:00",
                images_map={"/api/camera_proxy/camera.sat": sat_bytes},
            )
            with Image.open(out_png) as out_im:
                self.assertEqual(out_im.mode, "L")
                self.assertEqual(out_im.size, (eink_renderer.WIDTH, eink_renderer.HEIGHT))

            # Verify glance toggle hit-box is in the right-most quarter of the top strip
            porch_rects = [r for k, r, p in hits if k == "entity_toggle" and p == "light.porch"]
            self.assertEqual(len(porch_rects), 1)
            self.assertGreater(porch_rects[0][0], eink_renderer.WIDTH // 2)

            # Verify left-column entity toggle hit-box stays in the left half
            hall_rects = [r for k, r, p in hits if k == "entity_toggle" and p == "light.hall"]
            self.assertEqual(len(hall_rects), 1)
            self.assertLess(hall_rects[0][2], eink_renderer.WIDTH // 2 + 10)

            # Verify chart hit-box key matches collect_view_chart_entities
            chart_hits = [p for k, _r, p in hits if k == "chart_hours"]
            self.assertEqual(chart_hits, ["Temperature Trend"])


class TestTouchDashboard(unittest.TestCase):
    """Tests for gesture classification, timeframe cycling, and cache pruning."""

    def test_gestures_and_cycle_hours(self) -> None:
        self.assertEqual(touch_dashboard.classify_gesture(600, 500, 460, 510), "swipe_left")
        self.assertEqual(touch_dashboard.classify_gesture(150, 500, 290, 495), "swipe_right")
        self.assertEqual(touch_dashboard.classify_gesture(300, 500, 315, 510), "tap")
        self.assertEqual(touch_dashboard.cycle_hours(6), 24)
        self.assertEqual(touch_dashboard.cycle_hours(24), 48)
        self.assertEqual(touch_dashboard.cycle_hours(48), 6)
        self.assertEqual(touch_dashboard.cycle_hours(12), 24)

    def test_history_cache_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            now = 1000.0
            # Add expired entry + more than HISTORY_CACHE_MAX_ENTRIES fresh entries
            app.history_cache[(0, 24, ("sensor.expired",))] = (now - 120.0, {})
            total_fresh = touch_dashboard.HISTORY_CACHE_MAX_ENTRIES + 4
            for idx in range(total_fresh):
                app.history_cache[(0, 24, (f"sensor.s{idx}",))] = (now - 30.0 + idx, {})

            app._prune_history_cache(now)
            self.assertNotIn((0, 24, ("sensor.expired",)), app.history_cache)
            self.assertEqual(len(app.history_cache), touch_dashboard.HISTORY_CACHE_MAX_ENTRIES)
            # Oldest 4 fresh entries (idx 0..3) should be evicted; newest should remain
            self.assertNotIn((0, 24, ("sensor.s0",)), app.history_cache)
            self.assertIn((0, 24, (f"sensor.s{total_fresh - 1}",)), app.history_cache)
            for h in list(app.logger.handlers):
                h.close()
                app.logger.removeHandler(h)

    def test_image_cache_load_fallback_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\nHA_URL="http://192.168.1.10:8123"\nHA_TOKEN="tok"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [
                {
                    "title": "Sat",
                    "cards": [{"type": "picture", "image": "http://192.168.1.2:8000/satellite.png"}],
                }
            ]
            app.view_idx = 0

            with mock.patch.object(ha_client, "fetch_image", return_value=b"IMG1") as fetch_mock:
                res1 = app.load_view_images(force=False)
                res2 = app.load_view_images(force=False)
            self.assertEqual(res1, {"http://192.168.1.2:8000/satellite.png": b"IMG1"})
            self.assertEqual(res2, {"http://192.168.1.2:8000/satellite.png": b"IMG1"})
            self.assertEqual(fetch_mock.call_count, 1)

            # On forced refresh error, falls back to previously cached bytes
            with mock.patch.object(ha_client, "fetch_image", side_effect=RuntimeError("timeout")):
                res3 = app.load_view_images(force=True)
            self.assertEqual(res3, {"http://192.168.1.2:8000/satellite.png": b"IMG1"})

            # Pruning evicts expired and enforces IMAGE_CACHE_MAX_ENTRIES
            now = 2000.0
            app.image_cache.clear()
            app.image_cache["expired"] = (now - 120.0, b"old")
            total_fresh = touch_dashboard.IMAGE_CACHE_MAX_ENTRIES + 3
            for idx in range(total_fresh):
                app.image_cache[f"img_{idx}"] = (now - 20.0 + idx, b"x")
            app._prune_image_cache(now)
            self.assertNotIn("expired", app.image_cache)
            self.assertEqual(len(app.image_cache), touch_dashboard.IMAGE_CACHE_MAX_ENTRIES)
            self.assertNotIn("img_0", app.image_cache)
            self.assertIn(f"img_{total_fresh - 1}", app.image_cache)

            for h in list(app.logger.handlers):
                h.close()
                app.logger.removeHandler(h)

    def test_set_config_rejects_shell_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\nHA_DASHBOARD_PATH="kindle-dashboard"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [{"title": "Übersicht", "cards": []}]
            done = threading.Event()
            box: dict = {}
            app._cmd_queue.put(({"action": "set_config", "ha_dashboard_path": "$(id)"}, done, box))
            app._process_pending_commands()
            self.assertTrue(done.is_set())
            self.assertFalse(box.get("ok"))
            self.assertEqual(app.cfg["HA_DASHBOARD_PATH"], "kindle-dashboard")
            for h in list(app.logger.handlers):
                h.close()
                app.logger.removeHandler(h)

    def test_header_tap_toggles_bottom_controls_and_persists(self) -> None:
        view = {"title": "Overview", "cards": [{"type": "tile", "entity": "light.flur"}]}
        states = {"light.flur": {"state": "on", "attributes": {"friendly_name": "Hall"}}}
        renderer = eink_renderer.EinkDashboardRenderer()

        with tempfile.TemporaryDirectory() as tmp:
            out_shown = os.path.join(tmp, "shown.png")
            hits_shown = renderer.render_view(
                out_shown, [view], 0, states, {}, {}, {"batt": "80%", "fl": 8}, "OK", "12:00:00", show_controls=True
            )
            kinds_shown = {k for k, _r, _p in hits_shown}
            self.assertIn("toggle_controls", kinds_shown)
            self.assertIn("menu", kinds_shown)

            out_hidden = os.path.join(tmp, "hidden.png")
            hits_hidden = renderer.render_view(
                out_hidden, [view], 0, states, {}, {}, {"batt": "80%", "fl": 8}, "OK", "12:00:00", show_controls=False
            )
            kinds_hidden = {k for k, _r, _p in hits_hidden}
            self.assertIn("toggle_controls", kinds_hidden)
            self.assertTrue(kinds_hidden.isdisjoint({"prev", "next", "refresh", "fl_minus", "fl_plus", "clients", "menu", "exit"}))
            with Image.open(out_hidden) as im:
                self.assertEqual(im.size, (eink_renderer.WIDTH, eink_renderer.HEIGHT))
                self.assertEqual(im.mode, "L")

            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\nSHOW_CONTROLS=1\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [view]
            app.hit_boxes = [("toggle_controls", (0, 0, eink_renderer.WIDTH, 72), None)]
            self.assertTrue(app.show_controls)

            redraw, flash = app.handle_gesture(100, 30, 102, 32)
            self.assertEqual((redraw, flash), (True, True))
            self.assertFalse(app.show_controls)
            self.assertEqual(common.parse_config(cfg_path)["SHOW_CONTROLS"], "0")

            redraw2, flash2 = app.handle_gesture(100, 30, 102, 32)
            self.assertEqual((redraw2, flash2), (True, True))
            self.assertTrue(app.show_controls)
            self.assertEqual(common.parse_config(cfg_path)["SHOW_CONTROLS"], "1")

            for hnd in list(app.logger.handlers):
                hnd.close()
                app.logger.removeHandler(hnd)

    def test_chart_tap_cycles_timeframe_without_i18n_collision(self) -> None:
        self.assertEqual(i18n.t("en", "chart_range", key="Temp", hours=48), "Chart 'Temp': range 48h")
        self.assertEqual(i18n.t("de", "chart_range", key="Temp", hours=48), "Diagramm 'Temp': Zeitraum 48h")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\nUI_LANG="de"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [
                {
                    "title": "Übersicht",
                    "cards": [
                        {"type": "history-graph", "title": "Temp", "hours_to_show": 24, "entities": ["sensor.temp_a"]},
                    ],
                }
            ]
            app.hit_boxes = [("chart_hours", (20, 200, 738, 560), "Temp")]
            app.load_view_history = lambda force=False: {}  # type: ignore[method-assign]

            redraw, flash = app.handle_gesture(300, 350, 302, 352)
            self.assertEqual((redraw, flash), (True, False))
            self.assertEqual(app.chart_hours["Temp"], 48)
            self.assertIn("Temp", app.last_action)
            self.assertIn("48h", app.last_action)

            for hnd in list(app.logger.handlers):
                hnd.close()
                app.logger.removeHandler(hnd)


class TestPatternLock(unittest.TestCase):
    """Tests for Android-style 3x3 pattern lock math, hashing, rendering, and app lock flow."""

    def test_midpoints_parse_hash_and_verify(self) -> None:
        seq = pattern_lock.append_node([1], 3)
        self.assertEqual(seq, [1, 2, 3])
        seq2 = pattern_lock.append_node([1], 9)
        self.assertEqual(seq2, [1, 5, 9])
        # Already visited midpoint must not be duplicated
        seq3 = pattern_lock.append_node([2, 1], 3)
        self.assertEqual(seq3, [2, 1, 3])

        parsed = pattern_lock.parse_pattern_str("1-3-9")
        self.assertEqual(parsed, [1, 2, 3, 6, 9])
        with self.assertRaises(ValueError):
            pattern_lock.parse_pattern_str("1-2-3")

        h = pattern_lock.hash_pattern([1, 2, 3, 6, 9])
        self.assertRegex(h, r"^sha256\$[0-9a-f]{16}\$[0-9a-f]{64}$")
        self.assertTrue(pattern_lock.verify_pattern([1, 2, 3, 6, 9], h))
        self.assertFalse(pattern_lock.verify_pattern([1, 2, 3, 6, 8], h))
        self.assertFalse(pattern_lock.verify_pattern([1, 2, 3], h))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            common.update_config_values(
                {"LOCK_PATTERN_HASH": h, "LOCK_MODE": "control", "LOCK_TIMEOUT_SEC": "90"},
                cfg_path=cfg_path,
            )
            parsed_cfg = common.parse_config(cfg_path)
            self.assertEqual(parsed_cfg["LOCK_PATTERN_HASH"], h)
            self.assertEqual(parsed_cfg["LOCK_MODE"], "control")
            self.assertEqual(parsed_cfg["LOCK_TIMEOUT_SEC"], "90")

    def test_lock_screen_renders_cleanly_across_resolutions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for w, h in ((600, 800), (758, 1024)):
                out = os.path.join(tmp, f"lock_{w}x{h}.png")
                hits = pattern_lock.render_lock_screen(
                    out_path=out,
                    width=w,
                    height=h,
                    title="Muster-Sperre",
                    subtitle="Muster zeichnen",
                    drawn_nodes=[1, 2, 3, 6, 9],
                    show_lines=True,
                    error_msg="Falsches Muster",
                    telemetry={"batt": "88%", "fl": 10},
                    allow_cancel=True,
                )
                with Image.open(out) as im:
                    self.assertEqual(im.size, (w, h))
                    self.assertEqual(im.mode, "L")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0][0], "cancel")

    def test_control_mode_intercepts_toggle_unlocks_and_lockout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            h = pattern_lock.hash_pattern([1, 2, 3, 6, 9])
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    f'LOG_FILE="{log_path}"\n'
                    f"SCREEN_WIDTH=758\n"
                    f"SCREEN_HEIGHT=1024\n"
                    f"LOCK_MODE='control'\n"
                    f"LOCK_TIMEOUT_SEC=60\n"
                    f"LOCK_PATTERN_HASH='{h}'\n"
                )

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [{"title": "Übersicht", "cards": []}, {"title": "Räume", "cards": []}]
            app.hit_boxes = [
                ("entity_toggle", (20, 200, 340, 280), "climate.wohnzimmer"),
            ]
            app.states = {
                "climate.wohnzimmer": {"state": "heat", "attributes": {"current_temperature": 21.0, "temperature": 21.5}}
            }

            # Swipe navigation still works while locked in 'control' mode
            redraw, _ = app.handle_gesture(600, 500, 400, 500)
            self.assertTrue(redraw)
            self.assertEqual(app.view_idx, 1)
            self.assertFalse(app.lock_screen_active)

            # Protected control action triggers pattern lock screen
            redraw, _ = app.handle_gesture(100, 240, 102, 242)
            self.assertTrue(redraw)
            self.assertTrue(app.lock_screen_active)
            self.assertIsNotNone(app.pending_gesture)

            # 5 wrong attempts trigger 30s lockout
            for _i in range(5):
                app._handle_lock_release(0, 0, [1, 4, 7, 8])
            self.assertGreater(app.lockout_until, time.time())
            self.assertIn("30s lockout", app.lock_feedback_msg)

            # Clear lockout, unlock with valid pattern -> executes pending climate toast
            app.lockout_until = 0.0
            redraw, flash = app._handle_lock_release(0, 0, [1, 2, 3, 6, 9])
            self.assertTrue(redraw and flash)
            self.assertFalse(app.lock_screen_active)
            self.assertTrue(app.is_unlocked())
            self.assertIn("Climate:", app.last_action)

            for hnd in list(app.logger.handlers):
                hnd.close()
                app.logger.removeHandler(hnd)

    def test_language_selection_en_de_and_validation(self) -> None:
        self.assertEqual(i18n.normalize_lang("DE"), "de")
        self.assertEqual(i18n.normalize_lang("fr"), "en")
        self.assertEqual(common.validate_ui_lang("EN"), "en")
        with self.assertRaises(ValueError):
            common.validate_ui_lang("fr")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\nUI_LANG="en"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [{"title": "Overview", "cards": []}]
            self.assertEqual(app.ui_lang, "en")
            self.assertEqual(app.renderer.lang, "en")

            done = threading.Event()
            box: dict = {}
            app._cmd_queue.put(({"action": "set_config", "ui_lang": "de"}, done, box))
            redraw, flash, _reset = app._process_pending_commands()
            self.assertTrue(done.is_set())
            self.assertTrue(box.get("ok"))
            self.assertTrue(redraw and flash)
            self.assertEqual(app.ui_lang, "de")
            self.assertEqual(app.renderer.lang, "de")
            self.assertEqual(box["status"]["ui_lang"], "de")
            self.assertEqual(common.parse_config(cfg_path)["UI_LANG"], "de")

            done_bad = threading.Event()
            box_bad: dict = {}
            app._cmd_queue.put(({"action": "set_config", "ui_lang": "fr"}, done_bad, box_bad))
            app._process_pending_commands()
            self.assertTrue(done_bad.is_set())
            self.assertFalse(box_bad.get("ok"))
            self.assertEqual(app.ui_lang, "de")

            for hnd in list(app.logger.handlers):
                hnd.close()
                app.logger.removeHandler(hnd)


class TestClientIpControlAndHaSwitching(unittest.TestCase):
    """Tests for client IP access control, HA host profiles, and on-device host switching."""

    def test_ip_validation_and_ha_profile_storage(self) -> None:
        self.assertEqual(common.validate_ip_list("192.0.2.10, 192.0.2.10, 192.0.2.20"), "192.0.2.10,192.0.2.20")
        with self.assertRaises(ValueError):
            common.validate_ip_list("192.0.2.10;rm -rf /")

        self.assertEqual(common.validate_ha_url("http://192.0.2.49:8123/"), "http://192.0.2.49:8123")
        with self.assertRaises(ValueError):
            common.validate_ha_url("ftp://192.0.2.49")

        with tempfile.TemporaryDirectory() as tmp:
            profiles_path = os.path.join(tmp, "ha_profiles.json")
            host, profiles = common.upsert_ha_profile(
                "http://192.0.2.49:8123/", "tok_second", "main-dash", path=profiles_path
            )
            self.assertEqual(host, "192.0.2.49")
            self.assertEqual(profiles[host]["url"], "http://192.0.2.49:8123")
            loaded = common.load_ha_profiles(profiles_path)
            self.assertEqual(loaded["192.0.2.49"]["token"], "tok_second")
            self.assertEqual(loaded["192.0.2.49"]["dashboard_path"], "main-dash")

    def test_api_server_client_ip_filter_and_tracking(self) -> None:
        srv = device_server.KindleApiServer(
            port=0,
            get_status_cb=lambda: {"ok": True},
            dispatch_cmd_cb=lambda cmd: {"ok": True, "action": cmd.get("action")},
            host="127.0.0.1",
            blocked_ips=["192.0.2.55"],
        )
        srv.start()
        orig_norm = srv._normalize_client_ip
        try:
            self.assertFalse(srv.is_ip_allowed("192.0.2.55"))
            self.assertTrue(srv.is_ip_allowed("192.0.2.99"))
            self.assertTrue(srv.is_ip_allowed("127.0.0.1"))

            # Simulate LAN peer 192.0.2.55 hitting GET /api/status and POST /api/control
            srv._normalize_client_ip = lambda raw_ip: "192.0.2.55"  # type: ignore[method-assign]
            url_status = f"http://127.0.0.1:{srv.server_port}/api/status"
            with self.assertRaises(urllib.error.HTTPError) as ctx_get:
                urllib.request.urlopen(url_status, timeout=3)
            self.assertEqual(ctx_get.exception.code, 403)
            ctx_get.exception.close()

            req_post = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}/api/control",
                data=json.dumps({"action": "refresh"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_post:
                urllib.request.urlopen(req_post, timeout=3)
            self.assertEqual(ctx_post.exception.code, 403)
            ctx_post.exception.close()

            # Even blocked IPs are tracked so the user can see and allow them on-device
            seen = srv.get_seen_clients()
            self.assertIn("192.0.2.55", seen)
            self.assertFalse(seen["192.0.2.55"]["last_allowed"])

            # Unblock 192.0.2.55 -> now HTTP 200
            srv.set_blocked_ips([])
            with urllib.request.urlopen(url_status, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
        finally:
            srv._normalize_client_ip = orig_norm  # type: ignore[method-assign]
            srv.stop()

    def test_clients_screen_render_and_host_switching_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Verify rendering across resolutions (empty + populated)
            sample_clients = [
                {
                    "ip": "192.0.2.10",
                    "allowed": True,
                    "is_active_ha": True,
                    "has_token": True,
                    "last_seen_age_sec": 12,
                    "ha_url": "http://192.0.2.10:8123",
                },
                {
                    "ip": "192.0.2.49",
                    "allowed": False,
                    "is_active_ha": False,
                    "has_token": False,
                    "last_seen_age_sec": 125,
                    "ha_url": "http://192.0.2.49:8123",
                },
            ]
            for w, h in ((600, 800), (758, 1024)):
                renderer = eink_renderer.EinkDashboardRenderer(width=w, height=h, lang="de")
                out = os.path.join(tmp, f"clients_{w}x{h}.png")
                hits = renderer.render_clients_screen(
                    out_path=out,
                    clients=sample_clients,
                    active_ha_url="http://192.0.2.10:8123",
                    telemetry={"batt": "80%", "fl": 10},
                    last_action="OK",
                )
                with Image.open(out) as im:
                    self.assertEqual(im.size, (w, h))
                    self.assertEqual(im.mode, "L")
                hit_kinds = [k for k, _r, _p in hits]
                self.assertNotIn("clients_toggle_mode", hit_kinds)
                self.assertIn("client_toggle_allow", hit_kinds)
                self.assertIn("client_use_ha", hit_kinds)
                self.assertIn("client_pair", hit_kinds)
                self.assertIn("clients_pair_new", hit_kinds)
                self.assertIn("clients_close", hit_kinds)

                # Dashboard bottom bar must NOT include the old IPs button
                dash_out = os.path.join(tmp, f"dash_no_ips_{w}x{h}.png")
                dash_hits = renderer.render_view(
                    out_path=dash_out,
                    views=[{"title": "Overview", "cards": []}],
                    view_idx=0,
                    states={},
                    history_map={},
                    chart_hours_overrides={},
                    telemetry={"batt": "80%", "fl": 10},
                    last_action="OK",
                    ha_sync_str="12:00:00",
                    show_controls=True,
                )
                self.assertNotIn("clients", {k for k, _r, _p in dash_hits})

            # Verify TouchDashboardApp toggle mode, block/allow IP, and switch HA host
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    f'LOG_FILE="{log_path}"\n'
                    f'HA_URL="http://192.0.2.10:8123"\n'
                    f'HA_TOKEN="tok_primary"\n'
                    f'HA_DASHBOARD_PATH="kindle-dashboard"\n'
                    f'BLOCKED_IPS=""\n'
                )

            profiles_path = os.path.join(tmp, "ha_profiles.json")
            common.upsert_ha_profile("http://192.0.2.49:8123", "tok_second", "second-dash", path=profiles_path)

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            app.views = [{"title": "Overview", "cards": []}]
            def _noop_load_data(
                force_config: bool = False,
                force_history: bool = False,
                dash_path: str | None = None,
                cache_path: str = "",
            ) -> None:
                return None

            app.load_data = _noop_load_data  # type: ignore[method-assign]

            # Primary HA should have been auto-seeded into ha_profiles.json
            saved_profiles = common.load_ha_profiles(profiles_path)
            self.assertIn("192.0.2.10", saved_profiles)
            self.assertEqual(saved_profiles["192.0.2.10"]["token"], "tok_primary")

            # Open clients screen
            app.hit_boxes = [("clients", (500, 924, 580, 1008), None)]
            redraw, flash = app.handle_gesture(540, 960, 540, 960)
            self.assertEqual((redraw, flash), (True, True))
            self.assertTrue(app.clients_screen_active)

            # Block then allow 192.0.2.49
            app.hit_boxes = [
                ("client_toggle_allow", (480, 200, 600, 260), "192.0.2.49"),
                ("client_use_ha", (610, 200, 730, 260), "192.0.2.49"),
                ("clients_close", (380, 924, 742, 1008), None),
            ]
            app.handle_gesture(540, 230, 540, 230)
            self.assertIn("192.0.2.49", app.blocked_ips)
            self.assertFalse(app._is_ip_allowed("192.0.2.49"))
            app.handle_gesture(540, 230, 540, 230)
            self.assertNotIn("192.0.2.49", app.blocked_ips)
            self.assertTrue(app._is_ip_allowed("192.0.2.49"))
            app.handle_gesture(540, 230, 540, 230)
            self.assertIn("192.0.2.49", app.blocked_ips)
            self.assertFalse(app._is_ip_allowed("192.0.2.49"))

            # Switch HA to 192.0.2.49 -> unblocks it, switches URL/token/path, removes Lovelace cache
            fake_cache = os.path.join(tmp, "lovelace_cache.json")
            with open(fake_cache, "w", encoding="utf-8") as fh:
                fh.write("{}")
            orig_cache = ha_client.LOVELACE_CACHE
            ha_client.LOVELACE_CACHE = fake_cache
            try:
                redraw, flash = app.handle_gesture(670, 230, 670, 230)
            finally:
                ha_client.LOVELACE_CACHE = orig_cache

            self.assertEqual((redraw, flash), (True, True))
            self.assertFalse(app.clients_screen_active)
            self.assertFalse(os.path.exists(fake_cache))
            parsed_cfg = common.parse_config(cfg_path)
            self.assertEqual(parsed_cfg["HA_URL"], "http://192.0.2.49:8123")
            self.assertEqual(parsed_cfg["HA_TOKEN"], "tok_second")
            self.assertEqual(parsed_cfg["HA_DASHBOARD_PATH"], "second-dash")
            self.assertTrue(app._is_ip_allowed("192.0.2.49"))

            # Push a new HA profile over /api/control without activating first
            done_save = threading.Event()
            box_save: dict = {}
            app._cmd_queue.put(
                (
                    {
                        "action": "upsert_ha_profile",
                        "ha_url": "http://192.0.2.88:8123/",
                        "ha_token": "tok_pushed",
                        "ha_dashboard_path": "pushed-dash",
                        "activate": False,
                    },
                    done_save,
                    box_save,
                )
            )
            app._process_pending_commands()
            self.assertTrue(done_save.is_set())
            self.assertTrue(box_save.get("ok"))
            self.assertEqual(common.parse_config(cfg_path)["HA_URL"], "http://192.0.2.49:8123")
            saved_after = common.load_ha_profiles(profiles_path)
            self.assertEqual(saved_after["192.0.2.88"]["token"], "tok_pushed")
            self.assertEqual(saved_after["192.0.2.88"]["dashboard_path"], "pushed-dash")

            # Push with activate=True switches active HA immediately and never leaks token in status
            done_act = threading.Event()
            box_act: dict = {}
            app._cmd_queue.put(
                (
                    {
                        "action": "upsert_ha_profile",
                        "ha_url": "http://192.0.2.88:8123",
                        "ha_token": "tok_pushed_v2",
                        "ha_dashboard_path": "pushed-dash",
                        "activate": True,
                    },
                    done_act,
                    box_act,
                )
            )
            redraw_act, flash_act, reset_act = app._process_pending_commands()
            self.assertTrue(done_act.is_set())
            self.assertTrue(box_act.get("ok"))
            self.assertTrue(redraw_act and flash_act and reset_act)
            self.assertEqual(box_act["status"]["ha_url"], "http://192.0.2.88:8123")
            self.assertNotIn("tok_pushed", json.dumps(box_act["status"]))
            self.assertEqual(common.parse_config(cfg_path)["HA_TOKEN"], "tok_pushed_v2")

            # Configure 2nd dashboard (Sleep Display) + sleep interval + start_sleep_display action
            done_slp = threading.Event()
            box_slp: dict = {}
            app._cmd_queue.put(
                (
                    {
                        "action": "set_config",
                        "sleep_dashboard_path": "sleep-wall",
                        "sleep_interval_sec": 600,
                    },
                    done_slp,
                    box_slp,
                )
            )
            app._process_pending_commands()
            self.assertTrue(done_slp.is_set() and box_slp.get("ok"))
            self.assertEqual(app.sleep_dashboard_path, "sleep-wall")
            self.assertEqual(box_slp["status"]["sleep_dashboard_path"], "sleep-wall")
            self.assertEqual(box_slp["status"]["sleep_interval_sec"], 600)
            self.assertEqual(common.parse_config(cfg_path)["SLEEP_DASHBOARD_PATH"], "sleep-wall")

            done_go = threading.Event()
            box_go: dict = {}
            app._cmd_queue.put(({"action": "start_sleep_display"}, done_go, box_go))
            app._process_pending_commands()
            self.assertTrue(done_go.is_set() and box_go.get("ok"))
            self.assertTrue(app._pending_sleep_handoff)
            self.assertFalse(app.running)
            self.assertEqual(box_go["status"]["frontlight_max"], app.frontlight_max)

            app.running = True
            done_rb = threading.Event()
            box_rb: dict = {}
            app._cmd_queue.put(({"action": "reboot"}, done_rb, box_rb))
            app._process_pending_commands()
            self.assertTrue(done_rb.is_set() and box_rb.get("ok"))
            self.assertTrue(app._pending_reboot)
            self.assertFalse(app.running)

            # Verify in-app HA Dashboard Menu (main + options submenu) rendering and actions
            app.running = True
            app._pending_reboot = False
            app._pending_sleep_handoff = False
            app._pending_pattern_enroll = False
            menu_info = {
                "ha_url": "http://192.0.2.88:8123",
                "dashboard": "pushed-dash",
                "ip": "192.0.2.5",
                "autostart": True,
                "upstart_installed": False,
                "show_controls": True,
                "lock_mode": "off",
            }
            for mw, mh in ((600, 800), (758, 1024)):
                m_rend = eink_renderer.EinkDashboardRenderer(width=mw, height=mh, lang="de")
                m_out = os.path.join(tmp, f"menu_main_{mw}x{mh}.png")
                m_hits = m_rend.render_menu_screen(
                    out_path=m_out,
                    info=menu_info,
                    telemetry={"batt": "80%", "fl": 10},
                    last_action="OK",
                    submenu="main",
                )
                with Image.open(m_out) as im:
                    self.assertEqual(im.size, (mw, mh))
                    self.assertEqual(im.mode, "L")
                mkinds = {k for k, _r, _p in m_hits}
                self.assertEqual(mkinds, {"menu_close", "menu_sleep", "menu_open_options", "menu_exit"})
                self.assertNotIn("menu_sleep_once", mkinds)
                self.assertNotIn("menu_refresh", mkinds)
                self.assertNotIn("menu_clients", mkinds)
                self.assertNotIn("menu_rotate_api_token", mkinds)

                all_opt_kinds: set[str] = set()
                for opage in range(4):
                    o_out = os.path.join(tmp, f"menu_opts_{mw}x{mh}_p{opage}.png")
                    o_hits = m_rend.render_menu_screen(
                        out_path=o_out,
                        info=menu_info,
                        telemetry={"batt": "80%", "fl": 10},
                        last_action="OK",
                        submenu="options",
                        options_page=opage,
                    )
                    with Image.open(o_out) as im:
                        self.assertEqual(im.size, (mw, mh))
                        self.assertEqual(im.mode, "L")
                    okinds = {k for k, _r, _p in o_hits}
                    self.assertTrue({"menu_options_prev", "menu_back_main", "menu_options_next"}.issubset(okinds))
                    self.assertNotIn("menu_close", okinds)
                    all_opt_kinds.update(okinds)
                self.assertTrue(
                    {
                        "menu_clients",
                        "menu_toggle_lang",
                        "menu_toggle_upstart",
                        "menu_enroll_pattern",
                        "menu_clear_pattern",
                        "menu_cycle_lock",
                        "menu_toggle_remote_update",
                        "menu_cycle_charge_start",
                        "menu_cycle_charge_end",
                        "menu_open_gestures",
                        "menu_reboot",
                        "menu_back_main",
                    }.issubset(all_opt_kinds)
                )
                # When upstart is installed, Page 3 shows menu_toggle_autostart instead of menu_toggle_upstart
                inst_hits = m_rend.render_menu_screen(
                    out_path=os.path.join(tmp, f"menu_opts_{mw}x{mh}_inst.png"),
                    info={**menu_info, "upstart_installed": True},
                    telemetry={"batt": "80%", "fl": 10},
                    last_action="OK",
                    submenu="options",
                    options_page=2,
                )
                self.assertIn("menu_toggle_autostart", {k for k, _r, _p in inst_hits})

            app.hit_boxes = [("menu", (600, 924, 742, 1008), None)]
            redraw_m, flash_m = app.handle_gesture(650, 960, 650, 960)
            self.assertEqual((redraw_m, flash_m), (True, True))
            self.assertTrue(app.menu_screen_active)
            self.assertEqual(app.menu_submenu, "main")

            # Navigate into Options submenu, clear pattern, navigate back to main, then test pattern enrollment handoff
            app.hit_boxes = [("menu_open_options", (100, 100, 300, 200), None)]
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, True))
            self.assertEqual(app.menu_submenu, "options")

            app.lock_hash = "dummyhash"
            app.lock_mode = "control"
            app.hit_boxes = [("menu_clear_pattern", (100, 100, 300, 200), None)]
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, False))
            self.assertEqual(app.lock_hash, "")
            self.assertEqual(app.lock_mode, "off")

            app.hit_boxes = [("menu_back_main", (100, 100, 300, 200), None)]
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, True))
            self.assertEqual(app.menu_submenu, "main")

            # Toggle Remote Update opt-in: blocked while unpaired, succeeds once paired
            self.assertFalse(app.allow_remote_update)
            app.hit_boxes = [("menu_toggle_remote_update", (100, 100, 300, 200), None)]
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, False))
            self.assertFalse(app.allow_remote_update)

            _, app.ha_profiles = common.set_client_pairing_token("192.0.2.88", "paired-tok-abc", path=profiles_path)
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, False))
            self.assertTrue(app.allow_remote_update)
            self.assertEqual(common.parse_config(cfg_path)["ALLOW_REMOTE_UPDATE"], "1")
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (True, False))
            self.assertFalse(app.allow_remote_update)
            self.assertEqual(common.parse_config(cfg_path)["ALLOW_REMOTE_UPDATE"], "0")

            app.hit_boxes = [("menu_enroll_pattern", (100, 100, 300, 200), None)]
            self.assertEqual(app.handle_gesture(150, 150, 150, 150), (False, False))
            self.assertTrue(app._pending_pattern_enroll)
            self.assertFalse(app.running)
            app.running = True
            app._pending_pattern_enroll = False

            # HA set_view command while in menu returns directly to live dashboard
            app.views = [{"title": "Overview", "cards": []}]
            done_v = threading.Event()
            box_v: dict = {}
            app._cmd_queue.put(({"action": "set_view", "idx": 0}, done_v, box_v))
            app._process_pending_commands()
            self.assertTrue(done_v.is_set() and box_v.get("ok"))
            self.assertFalse(app.menu_screen_active)

            # Verify HA wakeup pull: updates dashboard & interval, and switches back to interactive only on newer off timestamp
            started_file = os.path.join(tmp, "sleep_started.ts")
            with open(started_file, "w", encoding="ascii") as fh:
                fh.write("1000\n")
            orig_started = touch_dashboard.SLEEP_STARTED_FILE
            touch_dashboard.SLEEP_STARTED_FILE = started_file
            try:
                app._device_id = "TESTDEV1"
                # Stale off timestamp (<= 1000) must NOT exit sleep mode (protects manual KUAL start)
                states_stale = {
                    "switch.kindle_sleep_mode": {
                        "state": "off",
                        "attributes": {
                            "kindle_device_id": "TESTDEV1",
                            "kindle_sleep_updated_ts": 900,
                            "kindle_sleep_dashboard": "night-view",
                            "kindle_sleep_interval_sec": 900,
                            "kindle_sleep_settings_ts": 1050,
                        },
                    }
                }
                self.assertFalse(app._sync_sleep_settings_from_ha(states_stale))
                self.assertEqual(app.sleep_dashboard_path, "night-view")
                self.assertEqual(common.parse_config(cfg_path)["SLEEP_DASHBOARD_PATH"], "night-view")
                self.assertEqual(common.parse_config(cfg_path)["SLEEP_INTERVAL_SEC"], "900")

                # Newer off timestamp (> 1000) MUST trigger switch back to Interactive Dashboard
                states_wake = {
                    "switch.kindle_sleep_mode": {
                        "state": "off",
                        "attributes": {
                            "kindle_device_id": "TESTDEV1",
                            "kindle_sleep_updated_ts": 1100,
                            "kindle_sleep_settings_ts": 1050,
                        },
                    }
                }
                self.assertTrue(app._sync_sleep_settings_from_ha(states_wake))
            finally:
                touch_dashboard.SLEEP_STARTED_FILE = orig_started

            for hnd in list(app.logger.handlers):
                hnd.close()
                app.logger.removeHandler(hnd)

    def test_remote_app_update_endpoint_and_bundle_integrity(self) -> None:
        import gzip
        import hashlib
        import io
        import tarfile
        import urllib.error
        import urllib.request

        scripts_dir = os.path.join(REPO_ROOT, "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import build_bundle  # type: ignore[import-not-found]

        # 1. Bundled archive in custom_components must match manifest.json & extensions/ha_dashboard/
        comp_dir = os.path.join(REPO_ROOT, "custom_components", "kindle_ha_dashboard")
        with open(os.path.join(comp_dir, "manifest.json"), encoding="utf-8") as fh:
            manifest = json.loads(fh.read())
        with open(os.path.join(comp_dir, "kindle_bundle.json"), encoding="utf-8") as fh:
            meta = json.loads(fh.read())
        with open(os.path.join(comp_dir, "kindle_bundle.tar.gz"), "rb") as bfh:
            tar_bytes = bfh.read()
        expected_tar, expected_files = build_bundle.build_bundle_bytes()

        self.assertEqual(meta["version"], manifest["version"])
        self.assertEqual(touch_dashboard.SW_VERSION, manifest["version"])
        self.assertEqual(meta["sha256"], hashlib.sha256(tar_bytes).hexdigest())
        self.assertEqual(tar_bytes, expected_tar)
        self.assertEqual(meta["files"], expected_files)
        for forbidden in ("config.sh", "ha_profiles.json", "autostart"):
            self.assertNotIn(forbidden, meta["files"])

        # 2. Verify security rejections on validate_and_apply_update_tar
        def make_tar(entries: dict) -> bytes:
            tb = io.BytesIO()
            with tarfile.open(fileobj=tb, mode="w", format=tarfile.USTAR_FORMAT) as tf:
                for name, data in entries.items():
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            gb = io.BytesIO()
            with gzip.GzipFile(filename="", mode="wb", fileobj=gb, mtime=0) as gz:
                gz.write(tb.getvalue())
            return gb.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            # Path traversal rejected
            bad_trav = make_tar({"../escape.py": b"x=1\n", "bin/touch_dashboard.py": b"x=1\n", "bin/dashboard.sh": b"echo ok\n"})
            with self.assertRaises(ValueError):
                touch_dashboard.validate_and_apply_update_tar(bad_trav, tmp)

            # Protected config.sh rejected
            bad_cfg = make_tar({"config.sh": b"HA_TOKEN=hacked\n", "bin/touch_dashboard.py": b"x=1\n", "bin/dashboard.sh": b"echo ok\n"})
            with self.assertRaises(ValueError):
                touch_dashboard.validate_and_apply_update_tar(bad_cfg, tmp)

            # Syntax error in Python rejected before modifying live files
            bad_py = make_tar({"bin/touch_dashboard.py": b"def broken(:\n", "bin/dashboard.sh": b"echo ok\n"})
            with self.assertRaises(ValueError):
                touch_dashboard.validate_and_apply_update_tar(bad_py, tmp)
            self.assertFalse(os.path.exists(os.path.join(tmp, "bin", "touch_dashboard.py")))

            # SHA-256 mismatch rejected
            with self.assertRaises(ValueError):
                touch_dashboard.validate_and_apply_update_tar(tar_bytes, tmp, expected_sha256="0" * 64)

            # 3. End-to-end HTTP POST /api/update with opt-in disabled (403) then enabled (200)
            cfg_path = os.path.join(tmp, "config.sh")
            orig_cfg_text = (
                'HA_URL="http://192.0.2.10:8123"\n'
                'HA_TOKEN="keep-secret-token"\n'
                'API_TOKEN="upd-tok"\n'
                'ALLOW_REMOTE_UPDATE="0"\n'
                f'LOG_FILE="{os.path.join(tmp, "upd.log")}"\n'
            )
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(orig_cfg_text)
            prof_path = os.path.join(tmp, "ha_profiles.json")
            with open(prof_path, "w", encoding="utf-8") as fh:
                fh.write('{"192.0.2.10":{"url":"http://192.0.2.10:8123","token":"keep"}}\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            self.assertFalse(app.allow_remote_update)

            def dispatch_sync(cmd: dict) -> dict:
                done = threading.Event()
                box: dict = {}
                app._cmd_queue.put((cmd, done, box))
                app._process_pending_commands()
                return box

            srv = device_server.KindleApiServer(
                host="127.0.0.1",
                port=0,
                get_status_cb=app.get_api_status,
                dispatch_cmd_cb=dispatch_sync,
                api_token="upd-tok",
            )
            srv.start()
            try:
                upd_url = f"http://127.0.0.1:{srv.server_port}/api/update"

                # Missing token -> 401
                req_unauth = urllib.request.Request(upd_url, data=tar_bytes, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                    urllib.request.urlopen(req_unauth, timeout=5)
                self.assertEqual(ctx_401.exception.code, 401)

                # Valid token, opt-in OFF -> 403
                req_disabled = urllib.request.Request(
                    upd_url,
                    data=tar_bytes,
                    method="POST",
                    headers={
                        "Authorization": "Bearer upd-tok",
                        "X-Update-Version": meta["version"],
                        "X-Update-Sha256": meta["sha256"],
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    urllib.request.urlopen(req_disabled, timeout=5)
                self.assertEqual(ctx_403.exception.code, 403)

                # Enable opt-in -> 200, installs files, triggers restart, preserves config.sh & ha_profiles.json
                app.allow_remote_update = True
                req_ok = urllib.request.Request(
                    upd_url,
                    data=tar_bytes,
                    method="POST",
                    headers={
                        "Authorization": "Bearer upd-tok",
                        "X-Update-Version": meta["version"],
                        "X-Update-Sha256": meta["sha256"],
                    },
                )
                with urllib.request.urlopen(req_ok, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body.get("ok"))
                self.assertTrue(body.get("restarting"))
                self.assertEqual(body.get("files"), len(expected_files))
                self.assertTrue(app._pending_restart)
                self.assertFalse(app.running)
                self.assertTrue(os.path.exists(os.path.join(tmp, "bin", "touch_dashboard.py")))
                with open(cfg_path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), orig_cfg_text)
                with open(prof_path, encoding="utf-8") as fh:
                    self.assertIn("keep", fh.read())
            finally:
                srv.stop()
                for hnd in list(app.logger.handlers):
                    hnd.close()
                    app.logger.removeHandler(hnd)

    def test_speke_pairing_per_instance_tokens_revocation_and_security(self) -> None:
        from unittest import mock
        import pairing_crypto

        # 1. Unpaired server refuses /api/control, /api/update (401) and /api/pair/* when closed (403)
        with tempfile.TemporaryDirectory() as tmp:
            usid_path = os.path.join(tmp, "usid")
            key_path = os.path.join(tmp, "local.key")
            with open(usid_path, "w", encoding="ascii") as fh:
                fh.write("B0D4220134567890")
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    'HA_URL="http://192.0.2.10:8123"\n'
                    'HA_TOKEN=""\n'
                    'API_TOKEN=""\n'
                    'ALLOW_REMOTE_UPDATE="1"\n'
                    f'LOG_FILE="{os.path.join(tmp, "pair.log")}"\n'
                )

            with mock.patch.object(secret_store, "USID_PATH", usid_path), mock.patch.object(
                secret_store, "LOCAL_KEY_PATH", key_path
            ):
                app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
                app._device_id = "TESTDEV1"
                app._pairing_session = pairing_crypto.PairingSession("TESTDEV1")
                # Remote Update must be forced OFF while unpaired
                self.assertFalse(app.allow_remote_update)
                self.assertFalse(app._has_any_api_token())

                srv = device_server.KindleApiServer(
                    host="127.0.0.1",
                    port=0,
                    get_status_cb=app.get_api_status,
                    dispatch_cmd_cb=lambda cmd: {"ok": True, "action": cmd.get("action"), "status": app.get_api_status()},
                    api_token="",
                    client_tokens={},
                    pairing_cb=app.handle_pairing_request,
                )
                app._api_server = srv
                srv.start()
                base = f"http://127.0.0.1:{srv.server_port}"
                try:
                    # Control & Update refused with 401 api_token_not_configured
                    for path, body in (
                        ("/api/control", json.dumps({"action": "verify_auth"}).encode("utf-8")),
                        ("/api/update", b"fake-tar-bytes"),
                    ):
                        req = urllib.request.Request(
                            f"{base}{path}",
                            data=body,
                            method="POST",
                            headers={"Content-Type": "application/json"},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(req, timeout=3)
                        self.assertEqual(ctx.exception.code, 401)
                        self.assertEqual(json.loads(ctx.exception.read().decode("utf-8")).get("error"), "api_token_not_configured")
                        ctx.exception.close()

                    # Pairing hello refused with 403 while closed
                    req_closed = urllib.request.Request(
                        f"{base}/api/pair/hello",
                        data=b"{}",
                        method="POST",
                        headers={"Content-Type": "application/json"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_cl:
                        urllib.request.urlopen(req_closed, timeout=3)
                    self.assertEqual(ctx_cl.exception.code, 403)
                    self.assertEqual(json.loads(ctx_cl.exception.read().decode("utf-8")).get("error"), "pairing_not_active")
                    ctx_cl.exception.close()

                    # 2. Wrong PIN x3 -> locks & closes pairing permanently (no auto-regenerate!)
                    p_info = app._pairing_session.start(target_ip="")
                    real_pin = p_info["pin"]
                    wrong_pin = f"{(int(real_pin) + 1) % 1_000_000:06d}"

                    for attempt in range(1, 4):
                        req_h = urllib.request.Request(f"{base}/api/pair/hello", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
                        with urllib.request.urlopen(req_h, timeout=3) as r_h:
                            h_data = json.loads(r_h.read().decode("utf-8"))
                        cpub, cha, _ck, _tok = pairing_crypto.client_compute_exchange(
                            wrong_pin, h_data["device_id"], h_data["nonce"], h_data["device_pub"]
                        )
                        req_f = urllib.request.Request(
                            f"{base}/api/pair/finish",
                            data=json.dumps({"nonce": h_data["nonce"], "client_pub": cpub, "confirm": cha}).encode("utf-8"),
                            method="POST",
                            headers={"Content-Type": "application/json"},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_w:
                            urllib.request.urlopen(req_f, timeout=3)
                        self.assertEqual(ctx_w.exception.code, 401)
                        w_payload = json.loads(ctx_w.exception.read().decode("utf-8"))
                        self.assertEqual(w_payload.get("error"), "invalid_pin")
                        self.assertEqual(w_payload.get("attempts_remaining"), 3 - attempt)
                        self.assertEqual(w_payload.get("locked"), attempt == 3)
                        ctx_w.exception.close()

                    # Session must now be closed with reason max_attempts
                    st_locked = app._pairing_session.status()
                    self.assertFalse(st_locked["active"])
                    self.assertEqual(st_locked["closed_reason"], "max_attempts")

                    # Render pairing screen in LOCKED state across resolutions
                    for pw, ph in ((600, 800), (758, 1024)):
                        pr = eink_renderer.EinkDashboardRenderer(width=pw, height=ph, lang="de")
                        p_out = os.path.join(tmp, f"pair_locked_{pw}x{ph}.png")
                        p_hits = pr.render_pairing_screen(
                            out_path=p_out,
                            pairing_info=st_locked,
                            device_ip="192.0.2.5",
                            api_port=8099,
                            telemetry={"batt": "80%", "fl": 8, "fl_max": 24},
                            last_action="Locked",
                        )
                        with Image.open(p_out) as im:
                            self.assertEqual(im.size, (pw, ph))
                        self.assertTrue({"pairing_new_code", "pairing_cancel"}.issubset({k for k, _r, _p in p_hits}))

                    # 3. Small-subgroup attack rejection (B = 1 and B = P - 1)
                    p_info2 = app._pairing_session.start(target_ip="")
                    req_h2 = urllib.request.Request(f"{base}/api/pair/hello", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req_h2, timeout=3) as r_h2:
                        h2 = json.loads(r_h2.read().decode("utf-8"))
                    for bad_pub in ("0000000000000001", format(pairing_crypto.P - 1, "x"), "not-hex"):
                        req_badpub = urllib.request.Request(
                            f"{base}/api/pair/finish",
                            data=json.dumps({"nonce": h2["nonce"], "client_pub": bad_pub, "confirm": "00" * 32}).encode("utf-8"),
                            method="POST",
                            headers={"Content-Type": "application/json"},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_bp:
                            urllib.request.urlopen(req_badpub, timeout=3)
                        self.assertEqual(ctx_bp.exception.code, 400)
                        self.assertEqual(json.loads(ctx_bp.exception.read().decode("utf-8")).get("error"), "invalid_public_key")
                        ctx_bp.exception.close()

                    # 4. Successful SPEKE-DH pairing derives identical 256-bit token, encrypts on disk, and authenticates /api/control
                    formatted_pin = pairing_crypto.format_pin_display(p_info2["pin"])
                    cpub2, cha2, expected_ck2, client_api_token = pairing_crypto.client_compute_exchange(
                        formatted_pin, h2["device_id"], h2["nonce"], h2["device_pub"]
                    )
                    self.assertGreaterEqual(len(client_api_token), 40)
                    req_ok_f = urllib.request.Request(
                        f"{base}/api/pair/finish",
                        data=json.dumps(
                            {"nonce": h2["nonce"], "client_pub": cpub2, "confirm": cha2, "client_id": "ha-uuid-1"}
                        ).encode("utf-8"),
                        method="POST",
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req_ok_f, timeout=3) as r_ok:
                        self.assertEqual(r_ok.status, 200)
                        ok_data = json.loads(r_ok.read().decode("utf-8"))
                    self.assertTrue(ok_data.get("ok"))
                    self.assertTrue(pairing_crypto.verify_server_confirm(ok_data["confirm"], expected_ck2))
                    self.assertFalse(ok_data["status"]["ha_token_configured"])
                    self.assertTrue(ok_data["status"]["api_token_configured"])
                    self.assertNotIn(client_api_token, json.dumps(ok_data))

                    # Persisted encrypted in ha_profiles.json
                    with open(app.profiles_path, "r", encoding="utf-8") as fh:
                        raw_prof = fh.read()
                    self.assertIn("enc:v1:usid+key:", raw_prof)
                    self.assertNotIn(client_api_token, raw_prof)

                    # Authenticated /api/control works immediately with derived token
                    req_ctrl = urllib.request.Request(
                        f"{base}/api/control",
                        data=json.dumps({"action": "verify_auth"}).encode("utf-8"),
                        method="POST",
                        headers={"Content-Type": "application/json", "Authorization": f"Bearer {client_api_token}"},
                    )
                    with urllib.request.urlopen(req_ctrl, timeout=3) as r_ctrl:
                        self.assertEqual(r_ctrl.status, 200)
                        self.assertTrue(json.loads(r_ctrl.read().decode("utf-8")).get("ok"))

                    # 5. Per-instance isolation & revocation preserves HA_TOKEN and auto-disables Remote Update when last revoked
                    common.upsert_ha_profile("http://127.0.0.1:8123", "ha-llat-keep-me", "kindle-dashboard", path=app.profiles_path)
                    common.set_client_pairing_token("192.0.2.99", "second-ha-paired-token", path=app.profiles_path)
                    app.ha_profiles = common.load_ha_profiles(app.profiles_path)
                    app._sync_api_tokens()

                    # Enable Remote Update now that paired instances exist
                    app.menu_screen_active = True
                    app.menu_submenu = "options"
                    app.hit_boxes = [("menu_toggle_remote_update", (10, 10, 100, 100), None)]
                    app.handle_gesture(50, 50, 50, 50)
                    self.assertTrue(app.allow_remote_update)

                    # Revoke 127.0.0.1 -> its API token is rejected (401), HA_TOKEN preserved, 192.0.2.99 still works
                    common.revoke_client_pairing_token("127.0.0.1", path=app.profiles_path)
                    app.ha_profiles = common.load_ha_profiles(app.profiles_path)
                    app._sync_api_tokens()
                    self.assertEqual(app.ha_profiles["127.0.0.1"]["token"], "ha-llat-keep-me")
                    self.assertEqual(app.ha_profiles["127.0.0.1"]["pairing_state"], "revoked")
                    self.assertTrue(app.allow_remote_update)  # 192.0.2.99 still paired

                    with self.assertRaises(urllib.error.HTTPError) as ctx_rev:
                        urllib.request.urlopen(req_ctrl, timeout=3)
                    self.assertEqual(ctx_rev.exception.code, 401)
                    ctx_rev.exception.close()

                    req_ctrl2 = urllib.request.Request(
                        f"{base}/api/control",
                        data=json.dumps({"action": "verify_auth"}).encode("utf-8"),
                        method="POST",
                        headers={"Content-Type": "application/json", "Authorization": "Bearer second-ha-paired-token"},
                    )
                    with urllib.request.urlopen(req_ctrl2, timeout=3) as r_ctrl2:
                        self.assertEqual(r_ctrl2.status, 200)

                    # Revoke last remaining instance -> Remote Update automatically turns OFF
                    common.revoke_client_pairing_token("192.0.2.99", path=app.profiles_path)
                    app.ha_profiles = common.load_ha_profiles(app.profiles_path)
                    app._sync_api_tokens()
                    self.assertFalse(app.allow_remote_update)

                    # 6. Bounded RAM seen-clients cap (max 15, evicts oldest unpaired first)
                    srv.set_client_tokens({"192.0.2.50": "keep-paired"})
                    srv.record_client("192.0.2.50", "/api/status", True)
                    for i in range(25):
                        srv.record_client(f"198.51.100.{i + 1}", "/api/status", True)
                    seen = srv.get_seen_clients()
                    self.assertLessEqual(len(seen), device_server.KindleApiServer.MAX_SEEN_CLIENTS)
                    self.assertIn("192.0.2.50", seen)

                    # 7. Priority sort in _build_client_entries: Active HA -> Paired -> Unpaired
                    app.cfg["HA_URL"] = "http://192.0.2.10:8123"
                    common.set_client_pairing_token("192.0.2.50", "keep-paired", path=app.profiles_path)
                    app.ha_profiles = common.load_ha_profiles(app.profiles_path)
                    entries = app._build_client_entries()
                    self.assertEqual(entries[0]["ip"], "192.0.2.10")
                    self.assertEqual(entries[1]["ip"], "192.0.2.50")
                    self.assertEqual(entries[1]["pairing_state"], "paired")
                finally:
                    srv.stop()
                    for hnd in list(app.logger.handlers):
                        hnd.close()
                        app.logger.removeHandler(hnd)

    def test_sleep_wakeup_telemetry_push_to_ha(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        received: list = []

        class _MockHaHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                received.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "body": json.loads(raw.decode("utf-8")),
                    }
                )
                resp = b'{"message":"Event kindle_ha_dashboard_telemetry fired."}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockHaHandler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = os.path.join(tmp, "config.sh")
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    fh.write(
                        f'HA_URL="http://127.0.0.1:{httpd.server_port}"\n'
                        'HA_TOKEN="mock-ha-token"\n'
                        'SLEEP_DASHBOARD_PATH="night-dash"\n'
                        f'LOG_FILE="{os.path.join(tmp, "sleep_tel.log")}"\n'
                    )
                app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
                app._device_id = "TESTKINDLE99"
                app.ha_sync_str = "13:05:00"
                try:
                    ok = app._push_telemetry_to_ha(
                        {"pct": 74, "mv": 3980, "ma": -22},
                        fl=0,
                        wifi_sig="4/5",
                    )
                    self.assertTrue(ok)
                    self.assertEqual(len(received), 1)
                    ev = received[0]
                    self.assertEqual(ev["path"], "/api/events/kindle_ha_dashboard_telemetry")
                    self.assertEqual(ev["auth"], "Bearer mock-ha-token")
                    self.assertEqual(ev["body"]["device_id"], "TESTKINDLE99")
                    self.assertEqual(ev["body"]["battery_pct"], 74)
                    self.assertEqual(ev["body"]["battery_mv"], 3980)
                    self.assertEqual(ev["body"]["battery_ma"], -22)
                    self.assertFalse(ev["body"]["charging"])
                    self.assertFalse(ev["body"]["dashboard_active"])
                    self.assertEqual(ev["body"]["wifi_signal"], "4/5")
                    self.assertEqual(ev["body"]["sleep_dashboard_path"], "night-dash")
                finally:
                    for hnd in list(app.logger.handlers):
                        hnd.close()
                        app.logger.removeHandler(hnd)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_on_charge_behavior_config_and_menu_cycle(self):
        self.assertEqual(common.validate_on_charge_start("sync_only"), "sync_only")
        self.assertEqual(common.validate_on_charge_end("sleep"), "sleep")
        with self.assertRaises(ValueError):
            common.validate_on_charge_start("sleep")
        with self.assertRaises(ValueError):
            common.validate_on_charge_end("invalid_mode")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    'HA_URL="http://127.0.0.1:8123"\n'
                    'HA_TOKEN="tok"\n'
                    'ON_CHARGE_START="wake_interactive"\n'
                    'ON_CHARGE_END="wake_interactive"\n'
                    f'LOG_FILE="{os.path.join(tmp, "ocb.log")}"\n'
                )
            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            try:
                self.assertEqual(app.on_charge_start, "wake_interactive")
                self.assertEqual(app.on_charge_end, "wake_interactive")
                # Simulate API set_config -> start=sync_only, end=sleep
                done = threading.Event()
                box: dict = {}
                app._cmd_queue.put(({"action": "set_config", "on_charge_start": "sync_only", "on_charge_end": "sleep"}, done, box))
                app._process_pending_commands()
                self.assertTrue(box.get("ok"))
                self.assertEqual(app.on_charge_start, "sync_only")
                self.assertEqual(app.on_charge_end, "sleep")
                self.assertEqual(common.parse_config(cfg_path)["ON_CHARGE_START"], "sync_only")
                self.assertEqual(common.parse_config(cfg_path)["ON_CHARGE_END"], "sleep")

                # Simulate Options menu render + tap on menu_cycle_charge_start & menu_cycle_charge_end
                out_png = os.path.join(tmp, "menu_opts.png")
                hits = app.renderer.render_menu_screen(
                    out_path=out_png,
                    info={"on_charge_start": app.on_charge_start, "on_charge_end": app.on_charge_end},
                    telemetry={"batt": "90%", "fl": 4, "fl_max": 24},
                    submenu="options",
                    options_page=2,
                )
                start_hit = next((h for h in hits if h[0] == "menu_cycle_charge_start"), None)
                end_hit = next((h for h in hits if h[0] == "menu_cycle_charge_end"), None)
                self.assertIsNotNone(start_hit)
                self.assertIsNotNone(end_hit)
                app.menu_screen_active = True
                app.menu_submenu = "options"
                app.hit_boxes = hits
                for hit_b in (start_hit, end_hit):
                    cx = (hit_b[1][0] + hit_b[1][2]) // 2
                    cy = (hit_b[1][1] + hit_b[1][3]) // 2
                    redraw, _ = app.handle_gesture(cx, cy, cx, cy)
                    self.assertTrue(redraw)
                self.assertEqual(app.on_charge_start, "ignore")
                self.assertEqual(app.on_charge_end, "ignore")
            finally:
                for hnd in list(app.logger.handlers):
                    hnd.close()
                    app.logger.removeHandler(hnd)

    def test_pw2_hardware_sensors_and_status_snapshot(self):
        orig_run = common.run_cmd
        common.run_cmd = lambda cmd, timeout=3.0: (
            "82%" if cmd == ["gasgauge-info", "-c"]
            else "4050 mV" if cmd == ["gasgauge-info", "-v"]
            else "-120 mA" if cmd == ["gasgauge-info", "-l"]
            else "1120 mAh" if cmd == ["gasgauge-info", "-m"]
            else "80" if cmd == ["gasgauge-info", "-k"]
            else ""
        )
        try:
            b = common.read_battery_info(sysfs_glob="")
            self.assertEqual(b["pct"], 82)
            self.assertEqual(b["mv"], 4050)
            self.assertEqual(b["ma"], -120)
            self.assertEqual(b["mah"], 1120)
            self.assertEqual(b["temp_c"], 26.7)
            sys_s = common.read_pw2_system_sensors()
            self.assertIn("cover_open", sys_s)
            self.assertIn("storage_free_mb", sys_s)
            self.assertIn("memory_used_pct", sys_s)
            self.assertIn("uptime_sec", sys_s)
        finally:
            common.run_cmd = orig_run

    def test_gesture_engine_p_recognizer_sliders_and_store(self):
        import math

        # 1. Multi-stroke X vs L recognition with scale & position invariance
        x_sample = [
            (100.0, 100.0, 0), (150.0, 150.0, 0), (200.0, 200.0, 0),
            (200.0, 100.0, 1), (150.0, 150.0, 1), (100.0, 200.0, 1),
        ]
        l_sample = [
            (100.0, 100.0, 0), (100.0, 200.0, 0), (100.0, 300.0, 0),
            (160.0, 300.0, 0), (220.0, 300.0, 0),
        ]
        templates = [
            {
                "id": "cross",
                "name": "Cross",
                "enabled": True,
                "action": "ha_event",
                "samples": [[[x, y, s] for x, y, s in x_sample]],
            },
            {
                "id": "letter_l",
                "name": "Letter L",
                "enabled": True,
                "action": "refresh",
                "samples": [[[x, y, s] for x, y, s in l_sample]],
            },
        ]
        # Scaled + shifted X candidate
        x_cand = [(x * 1.4 + 250.0, y * 1.4 + 320.0, s) for x, y, s in x_sample]
        m_x = gesture_engine.recognize_gesture(x_cand, templates)
        self.assertIsNotNone(m_x)
        self.assertEqual(m_x["id"], "cross")
        self.assertGreaterEqual(m_x["score"], 0.85)

        l_cand = [(x * 0.8 + 40.0, y * 0.8 + 60.0, s) for x, y, s in l_sample]
        m_l = gesture_engine.recognize_gesture(l_cand, templates)
        self.assertIsNotNone(m_l)
        self.assertEqual(m_l["id"], "letter_l")

        # Short tap and horizontal swipe guards
        self.assertTrue(gesture_engine.is_short_tap([(100.0, 100.0, 0), (112.0, 108.0, 0)]))
        self.assertIsNone(gesture_engine.recognize_gesture([(100.0, 100.0, 0), (112.0, 108.0, 0)], templates))
        self.assertTrue(gesture_engine.is_straight_horizontal_swipe([(400.0, 300.0, 0), (250.0, 305.0, 0), (120.0, 308.0, 0)]))

        # 2. Circle slider (+CW vs -CCW)
        cw_pts = [
            (300.0 + 80.0 * math.cos(math.radians(a)), 300.0 + 80.0 * math.sin(math.radians(a)), 0)
            for a in range(0, 270, 15)
        ]
        ccw_pts = list(reversed(cw_pts))
        res_cw = gesture_engine.analyze_circle_gesture(cw_pts)
        res_ccw = gesture_engine.analyze_circle_gesture(ccw_pts)
        self.assertIsNotNone(res_cw)
        self.assertIsNotNone(res_ccw)
        self.assertGreater(res_cw["sweep_deg"], 180.0)
        self.assertLess(res_ccw["sweep_deg"], -180.0)

        # 3. Vertical tile slider + multi-domain service payloads
        card_bounds = (20, 100, 360, 260)
        v_up = gesture_engine.analyze_vertical_tile_slider([(180.0, 230.0, 0), (182.0, 130.0, 0)], card_bounds)
        self.assertIsNotNone(v_up)
        self.assertGreater(v_up["delta_pct"], 25.0)
        self.assertLess(v_up["delta_pct"], 40.0)

        light_call = gesture_engine.compute_entity_slider_call(
            "light.desk", {"state": "on", "attributes": {"brightness": 128}}, 20.0
        )
        self.assertEqual(light_call[0], "light")
        self.assertEqual(light_call[1], "turn_on")
        self.assertEqual(light_call[2]["brightness_pct"], 70)

        clim_call = gesture_engine.compute_entity_slider_call(
            "climate.living", {"state": "heat", "attributes": {"temperature": 21.0, "min_temp": 15, "max_temp": 28, "target_temp_step": 0.5}}, 20.0
        )
        self.assertEqual(clim_call[0], "climate")
        self.assertEqual(clim_call[2]["temperature"], 22.0)

        cover_call = gesture_engine.compute_entity_slider_call("cover.blind", {"state": "open", "attributes": {"current_position": 40}}, 25.0)
        self.assertEqual(cover_call[2]["position"], 65)
        fan_call = gesture_engine.compute_entity_slider_call("fan.air", {"state": "on", "attributes": {"percentage": 50}}, -20.0)
        self.assertEqual(fan_call[2]["percentage"], 30)
        mp_call = gesture_engine.compute_entity_slider_call("media_player.tv", {"state": "playing", "attributes": {"volume_level": 0.4}}, 15.0)
        self.assertAlmostEqual(mp_call[2]["volume_level"], 0.55)
        num_call = gesture_engine.compute_entity_slider_call("number.target", {"state": "50", "attributes": {"min": 0, "max": 100, "step": 5}}, 10.0)
        self.assertEqual(num_call[2]["value"], 60.0)

        # 4. Store persistence, upsert preserving samples, toggle & delete
        with tempfile.TemporaryDirectory() as tmp:
            gpath = os.path.join(tmp, "gestures.json")
            st = gesture_engine.load_gesture_store(gpath)
            self.assertEqual(len(st["sliders"]), 1)
            st = gesture_engine.upsert_gesture_item(st, "template", {"id": "g1", "name": "Test G1", "samples": [[[0, 0, 0], [50, 50, 0]]]})
            st = gesture_engine.upsert_gesture_item(st, "template", {"id": "g1", "name": "Renamed G1"})
            self.assertEqual(len(st["templates"][0]["samples"]), 1)
            self.assertEqual(st["templates"][0]["name"], "Renamed G1")
            st = gesture_engine.toggle_gesture_item(st, "g1")
            self.assertFalse(st["templates"][0]["enabled"])
            saved = gesture_engine.save_gesture_store(gpath, st)
            reloaded = gesture_engine.load_gesture_store(gpath)
            self.assertEqual(reloaded["templates"][0]["id"], saved["templates"][0]["id"])
            st2 = gesture_engine.delete_gesture_item(reloaded, "g1")
            self.assertEqual(st2["templates"], [])

    def test_touch_dashboard_gesture_enrollment_and_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    'HA_URL="http://127.0.0.1:8123"\n'
                    'HA_TOKEN="tok"\n'
                    'UI_LANG="de"\n'
                    f'LOG_FILE="{os.path.join(tmp, "td.log")}"\n'
                )
            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            try:
                # Open Gestures screen from Options submenu (Page 2: Display & Gestures)
                opt_png = os.path.join(tmp, "opts.png")
                opt_hits = app.renderer.render_menu_screen(opt_png, info={}, telemetry={"batt": "90%", "fl": 4, "fl_max": 24}, submenu="options", options_page=1)
                g_btn = next((h for h in opt_hits if h[0] == "menu_open_gestures"), None)
                self.assertIsNotNone(g_btn)
                app.menu_screen_active = True
                app.menu_submenu = "options"
                app.hit_boxes = opt_hits
                gx = (g_btn[1][0] + g_btn[1][2]) // 2
                gy = (g_btn[1][1] + g_btn[1][3]) // 2
                redraw, _ = app.handle_gesture(gx, gy, gx, gy)
                self.assertTrue(redraw)
                self.assertTrue(app.gestures_screen_active)

                # Render gestures screen & tap + Neue Geste -> opens enrollment
                g_png = os.path.join(tmp, "gestures.png")
                g_hits = app.renderer.render_gestures_screen(g_png, app.gesture_store, {"batt": "90%", "fl": 4, "fl_max": 24})
                app.hit_boxes = g_hits
                add_btn = next(h for h in g_hits if h[0] == "gesture_add_new")
                ax = (add_btn[1][0] + add_btn[1][2]) // 2
                ay = (add_btn[1][1] + add_btn[1][3]) // 2
                redraw, _ = app.handle_gesture(ax, ay, ax, ay)
                self.assertTrue(redraw)
                self.assertTrue(app.gesture_enroll_active)

                # Draw 2 samples & save
                for _ in range(2):
                    stroke = [(100.0, 200.0, 0), (200.0, 400.0, 0), (300.0, 200.0, 0)]
                    app.handle_gesture(100, 200, 300, 200, stroke_pts=stroke)
                    e_hits = app.renderer.render_gesture_enroll_screen(
                        os.path.join(tmp, "enroll.png"),
                        app._enroll_target_name,
                        len(app._enroll_samples),
                        app._enroll_current_pts,
                        {"batt": "90%", "fl": 4, "fl_max": 24},
                    )
                    app.hit_boxes = e_hits
                    acc = next(h for h in e_hits if h[0] == "enroll_accept")
                    app.handle_gesture((acc[1][0] + acc[1][2]) // 2, (acc[1][1] + acc[1][3]) // 2, (acc[1][0] + acc[1][2]) // 2, (acc[1][1] + acc[1][3]) // 2)

                e_hits = app.renderer.render_gesture_enroll_screen(
                    os.path.join(tmp, "enroll2.png"),
                    app._enroll_target_name,
                    len(app._enroll_samples),
                    app._enroll_current_pts,
                    {"batt": "90%", "fl": 4, "fl_max": 24},
                )
                app.hit_boxes = e_hits
                sav = next(h for h in e_hits if h[0] == "enroll_save")
                app.handle_gesture((sav[1][0] + sav[1][2]) // 2, (sav[1][1] + sav[1][3]) // 2, (sav[1][0] + sav[1][2]) // 2, (sav[1][1] + sav[1][3]) // 2)
                self.assertFalse(app.gesture_enroll_active)
                self.assertTrue(app.gestures_screen_active)
                self.assertEqual(len(app.gesture_store["templates"][0]["samples"]), 2)

                # API upsert / export / import / delete
                for cmd in (
                    {"action": "upsert_gesture", "item_type": "slider", "item": {"id": "sl_lamp", "name": "Lamp", "kind": "circle", "target": "ha_entity", "entity_id": "light.desk"}},
                    {"action": "export_gestures"},
                    {"action": "delete_gesture", "id": "sl_lamp"},
                ):
                    done = threading.Event()
                    box: dict = {}
                    app._cmd_queue.put((cmd, done, box))
                    app._process_pending_commands()
                    self.assertTrue(box.get("ok"), msg=f"API cmd failed: {cmd} -> {box}")
                self.assertNotIn("sl_lamp", [s["id"] for s in app.gesture_store["sliders"]])
            finally:
                for hnd in list(app.logger.handlers):
                    hnd.close()
                    app.logger.removeHandler(hnd)


class TestMarkdownSupport(unittest.TestCase):
    def test_ha_client_render_template(self):
        sent_frames = []

        class _FakeWsSession:
            def __init__(self, messages):
                self._messages = list(messages)

            def __enter__(self):
                return (object(), bytearray())

            def __exit__(self, exc_type, exc, tb):
                return False

        def _fake_send(_sock, text):
            sent_frames.append(json.loads(text))

        # Happy path: subscription ack (result) followed by rendered event
        msgs = [
            json.dumps({"id": 1, "type": "result", "success": True, "result": None}),
            json.dumps({"id": 1, "type": "event", "event": {"result": "| **Today** | 37°/34° · Rainy |"}}),
        ]
        with mock.patch.object(ha_client, "_ws_session", return_value=_FakeWsSession(msgs)), \
             mock.patch.object(ha_client, "_ws_send_text", side_effect=_fake_send), \
             mock.patch.object(ha_client, "_ws_recv_message", side_effect=msgs):
            out = ha_client.render_template("http://127.0.0.1:8123/", "tok123", "{{ 1 + 1 }}")
        self.assertEqual(out, "| **Today** | 37°/34° · Rainy |")
        self.assertEqual(len(sent_frames), 1)
        self.assertEqual(sent_frames[0]["type"], "render_template")
        self.assertEqual(sent_frames[0]["template"], "{{ 1 + 1 }}")
        self.assertTrue(sent_frames[0]["report_errors"])

        # Event error raises RuntimeError
        err_msgs = [
            json.dumps({"id": 1, "type": "result", "success": True, "result": None}),
            json.dumps({"id": 1, "type": "event", "event": {"error": "UndefinedError"}}),
        ]
        with mock.patch.object(ha_client, "_ws_session", return_value=_FakeWsSession(err_msgs)), \
             mock.patch.object(ha_client, "_ws_send_text", side_effect=_fake_send), \
             mock.patch.object(ha_client, "_ws_recv_message", side_effect=err_msgs):
            with self.assertRaises(RuntimeError):
                ha_client.render_template("http://127.0.0.1:8123/", "tok123", "{{ bad }}")

        # Result failure raises RuntimeError
        fail_msgs = [
            json.dumps({"id": 1, "type": "result", "success": False, "error": {"code": "invalid_format"}}),
        ]
        with mock.patch.object(ha_client, "_ws_session", return_value=_FakeWsSession(fail_msgs)), \
             mock.patch.object(ha_client, "_ws_send_text", side_effect=_fake_send), \
             mock.patch.object(ha_client, "_ws_recv_message", side_effect=fail_msgs):
            with self.assertRaises(RuntimeError):
                ha_client.render_template("http://127.0.0.1:8123/", "tok123", "{{ bad }}")

        with self.assertRaises(ValueError):
            ha_client.render_template("", "tok", "{{ 1 }}")

    def test_collect_view_markdown_templates_and_parser(self):
        self.assertTrue(eink_renderer.has_jinja_template("Hello {{ states('sensor.a') }}"))
        self.assertTrue(eink_renderer.has_jinja_template("{% for x in [1] %}{{ x }}{% endfor %}"))
        self.assertFalse(eink_renderer.has_jinja_template("Plain static markdown"))
        self.assertFalse(eink_renderer.has_jinja_template(None))

        view = {
            "title": "Weather",
            "sections": [
                {
                    "cards": [
                        {"type": "markdown", "title": "Static", "content": "No jinja here"},
                        {"type": "markdown", "title": "{{ 'Forecast' }}", "content": "{{ states('sensor.d1') }}"},
                        {
                            "type": "horizontal-stack",
                            "cards": [
                                {"type": "markdown", "content": "{{ states('sensor.d1') }}"},
                                {"type": "markdown", "content": "{% if true %}Yes{% endif %}"},
                            ],
                        },
                    ]
                }
            ],
        }
        tpls = eink_renderer.collect_view_markdown_templates(view)
        self.assertEqual(
            tpls,
            [
                "{{ states('sensor.d1') }}",
                "{{ 'Forecast' }}",
                "{% if true %}Yes{% endif %}",
            ],
        )

        # Inline parser
        runs = eink_renderer._parse_markdown_inline("See **Today** (`rain`) and [link](https://example.com) *now*")
        self.assertIn(("Today", True), runs)
        plain_joined = "".join(t for t, _ in runs)
        self.assertEqual(plain_joined, "See Today (rain) and link now")

        # Block parser: headerless table + heading + list + hr + paragraph
        md = (
            "| | |\n"
            "|:---|---:|\n"
            "| **Today** | 37°/34° · Rainy |\n"
            "| **Sun** | 46°/33° · Cloudy |\n\n"
            "## Notes\n"
            "- Item one\n"
            "1. Step one\n"
            "---\n"
            "Paragraph text\n"
        )
        blocks = eink_renderer._parse_markdown_blocks(md)
        self.assertEqual([b["kind"] for b in blocks], ["table", "heading", "list_item", "list_item", "hr", "paragraph"])
        self.assertIsNone(blocks[0]["header"])
        self.assertEqual(blocks[0]["alignments"], ["left", "right"])
        self.assertEqual(len(blocks[0]["rows"]), 2)
        self.assertEqual(blocks[1]["level"], 2)

    def test_render_markdown_card_in_weather_layout_and_text_only(self):
        tpl = "{% for i in range(5) %}{{ i }}{% endfor %}"
        rendered_md = (
            "| | |\n"
            "|:---|---:|\n"
            "| **Today** | 37°/34° · Rainy · 0.21in |\n"
            "| **Tomorrow** | 45°/30° · Sunny |\n"
            "| **Sun** | 46°/33° · Cloudy · 0.01in |\n"
            "| **Mon** | 44°/39° · Pouring · 1.08in |\n"
            "| **Tue** | 42°/30° · Sunny |"
        )
        view = {
            "title": "Weather",
            "sections": [
                {
                    "cards": [
                        {
                            "type": "sensor",
                            "entity": "sensor.temp",
                            "graph": "line",
                            "hours_to_show": 24,
                            "name": "Temp Trend",
                        },
                        {
                            "type": "markdown",
                            "title": "5-Day Forecast",
                            "content": tpl,
                        },
                    ]
                }
            ],
        }
        now = time.time()
        states = {"sensor.temp": {"state": "37", "attributes": {"unit_of_measurement": "°F"}}}
        history = {"sensor.temp": [(now - 3600 * i, 35.0 + i * 0.5) for i in range(12, -1, -1)]}
        renderer = eink_renderer.EinkDashboardRenderer(width=758, height=1024)
        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "weather_md.png")
            renderer.render_view(
                out_path=out_png,
                views=[view],
                view_idx=0,
                states=states,
                history_map=history,
                chart_hours_overrides={},
                telemetry={"batt": "90%", "fl": 4, "fl_max": 24},
                last_action="OK",
                ha_sync_str="08:00:00",
                markdown_map={tpl: rendered_md},
            )
            with Image.open(out_png) as im:
                self.assertEqual(im.size, (758, 1024))
                # Verify bottom region (where 5-Day Forecast markdown card sits) has non-white pixels
                bottom_crop = im.crop((20, 620, 738, 880))
                extrema = bottom_crop.getextrema()
                self.assertLess(extrema[0], 100, "Expected rendered markdown card content in bottom region")

            # Also verify text_only + mixed markdown blocks render cleanly without errors
            mixed_view = {
                "title": "Notes",
                "cards": [
                    {
                        "type": "markdown",
                        "text_only": True,
                        "content": "# Summary\n- **Bold** bullet with a long sentence that wraps across the card width cleanly\n---\n| A | B | C |\n|---|:---:|---:|\n| 1 | 2 | 3 |",
                    }
                ],
            }
            out_mixed = os.path.join(tmp, "mixed_md.png")
            renderer.render_view(
                out_path=out_mixed,
                views=[mixed_view],
                view_idx=0,
                states={},
                history_map={},
                chart_hours_overrides={},
                telemetry={"batt": "90%", "fl": 4, "fl_max": 24},
                last_action="OK",
                ha_sync_str="08:00:00",
            )
            self.assertTrue(os.path.exists(out_mixed))

    def test_markdown_cache_load_fallback_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    'HA_URL="http://127.0.0.1:8123"\n'
                    'HA_TOKEN="tok"\n'
                    f'LOG_FILE="{os.path.join(tmp, "td.log")}"\n'
                )
            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            try:
                tpl = "{{ states('sensor.kindle_weather_day_3') }}"
                app.views = [{"title": "Weather", "cards": [{"type": "markdown", "title": "5-Day", "content": tpl}]}]
                app.view_idx = 0

                with mock.patch.object(ha_client, "render_template", return_value="Sun · 46°/33°") as m_tpl:
                    res1 = app.load_view_markdown(force=False)
                    res2 = app.load_view_markdown(force=False)
                self.assertEqual(res1[tpl], "Sun · 46°/33°")
                self.assertEqual(res2[tpl], "Sun · 46°/33°")
                self.assertEqual(m_tpl.call_count, 1)

                # Force refresh with network error falls back to stale cache
                with mock.patch.object(ha_client, "render_template", side_effect=RuntimeError("offline")):
                    res3 = app.load_view_markdown(force=True)
                self.assertEqual(res3[tpl], "Sun · 46°/33°")

                # Cache pruning caps entries at MARKDOWN_CACHE_MAX_ENTRIES
                now = time.time()
                for idx in range(touch_dashboard.MARKDOWN_CACHE_MAX_ENTRIES + 5):
                    app.markdown_cache[f"{{{{ {idx} }}}}"] = (now - idx * 0.1, str(idx))
                app._prune_markdown_cache(now)
                self.assertLessEqual(len(app.markdown_cache), touch_dashboard.MARKDOWN_CACHE_MAX_ENTRIES)
            finally:
                for hnd in list(app.logger.handlers):
                    hnd.close()
                    app.logger.removeHandler(hnd)


if __name__ == "__main__":
    unittest.main()
