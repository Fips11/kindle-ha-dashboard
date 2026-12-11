"""Offline dry-run and syntax validation tests for Windows/Linux installer scripts."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile
from typing import Optional
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
EXT_BIN_DIR = os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin")


def _find_powershell() -> Optional[str]:
    return shutil.which("powershell") or shutil.which("pwsh")


def _find_bash() -> Optional[str]:
    git_bash = r"C:\Program Files\Git\bin\bash.exe"
    if os.name == "nt" and os.path.exists(git_bash):
        return git_bash
    return shutil.which("bash")


class TestInstallers(unittest.TestCase):
    """Validate installer dry-run and script syntax for PowerShell and Bash/sh."""

    def test_install_usb_ps1_dry_run_unix_lf_and_token_isolation(self) -> None:
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("No PowerShell executable installed on host")

        ps1 = os.path.join(SCRIPTS_DIR, "install_usb.ps1")
        with tempfile.TemporaryDirectory() as fake_mount:
            cmd = [ps_bin, "-NoProfile"]
            if os.name == "nt":
                cmd.extend(["-ExecutionPolicy", "Bypass"])
            cmd.extend(
                [
                    "-File",
                    ps1,
                    "-KindleDrive",
                    fake_mount,
                    "-EnvFile",
                    "",
                    "-HaUrl",
                    "http://10.0.0.10:8123",
                    "-HaToken",
                    "dummy_usb_test_token_123",
                    "-DashboardPath",
                    "custom-kindle",
                    "-EnableAutostartFlag",
                    "-NonInteractive",
                ]
            )
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

            installed_root = os.path.join(fake_mount, "extensions", "ha_dashboard")
            self.assertTrue(os.path.exists(os.path.join(installed_root, "autostart")))
            self.assertTrue(os.path.exists(os.path.join(installed_root, "bin", "install_autostart.sh")))
            self.assertTrue(os.path.exists(os.path.join(installed_root, "bin", "dashboard.sh")))

            for root, _dirs, files in os.walk(installed_root):
                for name in files:
                    p = os.path.join(root, name)
                    with open(p, "rb") as fh:
                        raw = fh.read()
                    self.assertNotIn(b"\r\n", raw, msg=f"CRLF found in {p}")
                    self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), msg=f"UTF-8 BOM found in {p}")

            with open(os.path.join(installed_root, "config.sh"), "r", encoding="utf-8") as fh:
                target_cfg = fh.read()
            self.assertIn('HA_URL="http://10.0.0.10:8123"', target_cfg)
            self.assertIn('HA_TOKEN="dummy_usb_test_token_123"', target_cfg)
            self.assertIn('HA_DASHBOARD_PATH="custom-kindle"', target_cfg)

            with open(
                os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "config.sh"),
                "r",
                encoding="utf-8",
            ) as fh:
                repo_cfg = fh.read()
            self.assertIn('HA_TOKEN=""', repo_cfg)

    def test_install_usb_sh_dry_run_unix_lf_and_token_isolation(self) -> None:
        if os.name == "nt":
            self.skipTest("install_usb.sh dry-run runs on POSIX hosts")
        bash = _find_bash()
        if not bash:
            self.skipTest("No bash executable installed on host")

        sh_script = os.path.join(SCRIPTS_DIR, "install_usb.sh")
        with tempfile.TemporaryDirectory() as fake_mount:
            proc = subprocess.run(
                [
                    bash,
                    sh_script,
                    "--mount",
                    fake_mount,
                    "--env-file",
                    "",
                    "--ha-url",
                    "http://10.0.0.10:8123",
                    "--ha-token",
                    "dummy_usb_sh_token_123",
                    "--dashboard-path",
                    "custom-kindle",
                    "--enable-autostart-flag",
                    "--non-interactive",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

            installed_root = os.path.join(fake_mount, "extensions", "ha_dashboard")
            self.assertTrue(os.path.exists(os.path.join(installed_root, "autostart")))
            with open(os.path.join(installed_root, "config.sh"), "r", encoding="utf-8") as fh:
                target_cfg = fh.read()
            self.assertIn('HA_URL="http://10.0.0.10:8123"', target_cfg)
            self.assertIn('HA_TOKEN="dummy_usb_sh_token_123"', target_cfg)
            self.assertIn('HA_DASHBOARD_PATH="custom-kindle"', target_cfg)

    def test_powershell_scripts_ast_syntax(self) -> None:
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("No PowerShell executable installed on host")

        ps_files = sorted(glob.glob(os.path.join(SCRIPTS_DIR, "*.ps1")))
        self.assertGreaterEqual(len(ps_files), 4)
        env = dict(os.environ)
        env["PS_TEST_FILES"] = json.dumps(ps_files)
        ps_cmd = (
            "$files = ConvertFrom-Json $env:PS_TEST_FILES; "
            "$errs = @(); "
            "foreach ($f in $files) { "
            "$t=$null; $p=$null; "
            "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$p); "
            "if ($p.Count -gt 0) { $errs += \"$f`: $($p[0].Message)\" } "
            "}; "
            "if ($errs.Count -gt 0) { Write-Error ($errs -join '; '); exit 1 }"
        )
        proc = subprocess.run(
            [ps_bin, "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_shell_scripts_syntax_if_bash_available(self) -> None:
        bash = _find_bash()
        if not bash:
            self.skipTest("No bash executable installed on host")

        sh_files = sorted(
            glob.glob(os.path.join(SCRIPTS_DIR, "*.sh"))
            + glob.glob(os.path.join(EXT_BIN_DIR, "*.sh"))
        )
        self.assertGreaterEqual(len(sh_files), 6)
        for p in sh_files:
            with open(p, "rb") as fh:
                raw = fh.read().replace(b"\r\n", b"\n")
            proc = subprocess.run(
                [bash, "-n", "-s"],
                input=raw,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{p}: {proc.stderr.decode('utf-8', errors='replace')}")


if __name__ == "__main__":
    unittest.main()
