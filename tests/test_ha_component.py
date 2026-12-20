"""Offline validation tests for custom_components/kindle_ha_dashboard."""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import tempfile
import unittest

from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
COMP_DIR = os.path.join(REPO_ROOT, "custom_components", "kindle_ha_dashboard")


def _key_shape(obj: object) -> object:
    """Return nested dict key structure without leaf values."""
    if isinstance(obj, dict):
        return {k: _key_shape(v) for k, v in sorted(obj.items())}
    return None


class TestHaCustomComponent(unittest.TestCase):
    """Validate manifest, HACS metadata, translations, Python syntax, and pure helpers."""

    def test_hacs_metadata_license_and_ci(self) -> None:
        hacs_path = os.path.join(REPO_ROOT, "hacs.json")
        self.assertTrue(os.path.isfile(hacs_path))
        with open(hacs_path, "r", encoding="utf-8") as fh:
            hacs = json.load(fh)
        self.assertEqual(hacs["name"], "Kindle HA E-Ink Dashboard")
        self.assertTrue(hacs["homeassistant"])
        self.assertIs(hacs["render_readme"], True)

        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "LICENSE")))
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, ".github", "workflows", "validate.yml")))

    def test_brand_icons(self) -> None:
        brand_dir = os.path.join(COMP_DIR, "brand")
        for fname, expected_size in (("icon.png", (256, 256)), ("icon@2x.png", (512, 512))):
            p = os.path.join(brand_dir, fname)
            self.assertTrue(os.path.isfile(p), msg=f"Missing brand asset: {p}")
            with Image.open(p) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(im.size, expected_size)
                self.assertEqual(im.mode, "RGBA")

    def test_manifest_and_translations_json(self) -> None:
        manifest_path = os.path.join(COMP_DIR, "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["domain"], "kindle_ha_dashboard")
        self.assertTrue(manifest["config_flow"])
        self.assertIn("issue_tracker", manifest)
        self.assertEqual(
            manifest.get("zeroconf"), [{"type": "_kindle-ha._tcp.local."}]
        )
        self.assertEqual(manifest.get("dependencies"), ["lovelace", "network", "zeroconf"])
        keys = list(manifest.keys())
        self.assertEqual(keys[:2], ["domain", "name"])
        self.assertEqual(keys[2:], sorted(keys[2:]))

        shapes = []
        loaded = []
        for rel in ("strings.json", os.path.join("translations", "en.json"), os.path.join("translations", "de.json")):
            p = os.path.join(COMP_DIR, rel)
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("config", data)
            self.assertIn("user", data["config"]["step"])
            self.assertIn("manual", data["config"]["step"])
            self.assertIn("options", data)
            self.assertIn("services", data)
            self.assertIn("entity", data)
            shapes.append(_key_shape(data))
            loaded.append(data)
        self.assertEqual(shapes[0], shapes[1])
        self.assertEqual(shapes[0], shapes[2])
        self.assertEqual(loaded[0], loaded[1])

        services_path = os.path.join(COMP_DIR, "services.yaml")
        self.assertTrue(os.path.isfile(services_path))
        with open(services_path, "r", encoding="utf-8") as fh:
            srv_txt = fh.read()
        self.assertIn("push_ha_profile:", srv_txt)
        for srv_name in ("upsert_gesture:", "delete_gesture:", "import_gestures:", "export_gestures:"):
            self.assertIn(srv_name, srv_txt)
        for field in ("device_id:", "ha_url:", "ha_token:", "ha_dashboard_path:", "activate:", "gesture_id:", "item_type:", "store:"):
            self.assertIn(field, srv_txt)

    def test_all_python_files_compile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_files = []
            for root, _dirs, files in os.walk(COMP_DIR):
                for name in files:
                    if name.endswith(".py"):
                        py_files.append(os.path.join(root, name))
            self.assertGreaterEqual(len(py_files), 12)
            for path in py_files:
                cfile = os.path.join(tmp, os.path.basename(path) + "c")
                py_compile.compile(path, cfile=cfile, doraise=True)

    def test_brightness_conversion_roundtrip(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "kindle_ha_const", os.path.join(COMP_DIR, "const.py")
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod.ha_to_kindle_brightness(0), 0)
        self.assertEqual(mod.kindle_to_ha_brightness(0), 0)
        self.assertEqual(mod.ha_to_kindle_brightness(255), 24)
        self.assertEqual(mod.kindle_to_ha_brightness(24), 255)
        for level in (1, 6, 12, 18, 24):
            ha_b = mod.kindle_to_ha_brightness(level)
            self.assertEqual(mod.ha_to_kindle_brightness(ha_b), level)

        self.assertTrue(mod.is_ip_literal("192.0.2.10"))
        self.assertFalse(mod.is_ip_literal("homeassistant.local"))
        self.assertEqual(mod.format_host_for_url("192.0.2.10"), "192.0.2.10")
        self.assertEqual(mod.format_host_for_url("fe80::1"), "[fe80::1]")
        self.assertEqual(mod.EVENT_TELEMETRY, "kindle_ha_dashboard_telemetry")
        self.assertEqual(mod.normalize_ha_url("http://192.0.2.10:8123/"), "http://192.0.2.10:8123")
        with self.assertRaises(ValueError):
            mod.normalize_ha_url("ftp://192.0.2.10")
        self.assertEqual(mod.validate_dashboard_path("kindle-dashboard"), "kindle-dashboard")
        with self.assertRaises(ValueError):
            mod.validate_dashboard_path("bad;path")

    def test_speke_pairing_crypto_interop_with_kindle(self) -> None:
        ha_spec = importlib.util.spec_from_file_location(
            "ha_pairing_crypto", os.path.join(COMP_DIR, "pairing_crypto.py")
        )
        kd_spec = importlib.util.spec_from_file_location(
            "kd_pairing_crypto",
            os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin", "pairing_crypto.py"),
        )
        assert ha_spec is not None and ha_spec.loader is not None
        assert kd_spec is not None and kd_spec.loader is not None
        ha_mod = importlib.util.module_from_spec(ha_spec)
        kd_mod = importlib.util.module_from_spec(kd_spec)
        ha_spec.loader.exec_module(ha_mod)
        kd_spec.loader.exec_module(kd_mod)

        self.assertEqual(ha_mod.P, kd_mod.P)
        self.assertEqual(ha_mod.Q, kd_mod.Q)
        self.assertTrue(ha_mod.is_pairing_pin("482 917"))
        self.assertTrue(ha_mod.is_pairing_pin("482-917"))
        self.assertFalse(ha_mod.is_pairing_pin("long-manual-token-value"))

        session = kd_mod.PairingSession("G090ABC1")
        started = session.start(target_ip="192.0.2.20")
        code, hello = session.handle_hello("192.0.2.20")
        self.assertEqual(code, 200)
        cpub, cha, exp_ck, ha_token = ha_mod.client_compute_exchange(
            started["pin_display"], hello["device_id"], hello["nonce"], hello["device_pub"]
        )
        fcode, fin, kd_token = session.handle_finish(
            "192.0.2.20", hello["nonce"], cpub, cha
        )
        self.assertEqual(fcode, 200)
        self.assertEqual(ha_token, kd_token)
        self.assertTrue(ha_mod.verify_server_confirm(fin["confirm"], exp_ck))

        # Verify strings.json has ha_profile step and all pairing error keys
        with open(os.path.join(COMP_DIR, "strings.json"), "r", encoding="utf-8") as fh:
            strings = json.load(fh)
        self.assertIn("ha_profile", strings["config"]["step"])
        for err_key in ("pairing_not_active", "invalid_pin", "pairing_locked", "pairing_ip_mismatch"):
            self.assertIn(err_key, strings["config"]["error"])


if __name__ == "__main__":
    unittest.main()
