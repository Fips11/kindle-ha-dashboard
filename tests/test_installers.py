"""Offline dry-run and syntax validation tests for Windows/Linux installer scripts."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
EXT_BIN_DIR = os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin")


class TestInstallers(unittest.TestCase):
    """Validate installer dry-run and script syntax for PowerShell and Bash/sh."""

    def test_install_usb_ps1_dry_run_unix_lf_and_token_isolation(self) -> None:
        ps1 = os.path.join(SCRIPTS_DIR, "install_usb.ps1")
        with tempfile.TemporaryDirectory() as fake_mount:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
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
                ],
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

    def test_powershell_scripts_ast_syntax(self) -> None:
        ps_files = sorted(glob.glob(os.path.join(SCRIPTS_DIR, "*.ps1")))
        self.assertGreaterEqual(len(ps_files), 4)
        files_json = json.dumps(ps_files)
        ps_cmd = (
            f"$files = ConvertFrom-Json '{files_json}'; "
            "$errs = @(); "
            "foreach ($f in $files) { "
            "$t=$null; $p=$null; "
            "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$p); "
            "if ($p.Count -gt 0) { $errs += \"$f`: $($p[0].Message)\" } "
            "}; "
            "if ($errs.Count -gt 0) { Write-Error ($errs -join '; '); exit 1 }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_shell_scripts_syntax_if_bash_available(self) -> None:
        git_bash = r"C:\Program Files\Git\bin\bash.exe"
        bash = git_bash if os.path.exists(git_bash) else shutil.which("bash")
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
