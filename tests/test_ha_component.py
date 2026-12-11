"""Offline validation tests for custom_components/kindle_ha_dashboard."""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import tempfile
import unittest

COMP_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), "..", "custom_components", "kindle_ha_dashboard"
    )
)


class TestHaCustomComponent(unittest.TestCase):
    """Validate manifest, translations, Python syntax, and pure helpers."""

    def test_manifest_and_translations_json(self) -> None:
        manifest_path = os.path.join(COMP_DIR, "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["domain"], "kindle_ha_dashboard")
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(
            manifest.get("zeroconf"), [{"type": "_kindle-ha._tcp.local."}]
        )

        for rel in ("strings.json", os.path.join("translations", "en.json"), os.path.join("translations", "de.json")):
            p = os.path.join(COMP_DIR, rel)
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("config", data)
            self.assertIn("entity", data)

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


if __name__ == "__main__":
    unittest.main()
