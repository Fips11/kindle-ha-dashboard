#!/usr/bin/env python3
"""Build deterministic Kindle extension update bundle inside the HA custom component.

Packages extensions/ha_dashboard/ (excluding user config/secrets and caches) into:
  - custom_components/kindle_ha_dashboard/kindle_bundle.tar.gz
  - custom_components/kindle_ha_dashboard/kindle_bundle.json
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "extensions" / "ha_dashboard"
COMP_DIR = REPO_ROOT / "custom_components" / "kindle_ha_dashboard"
MANIFEST_PATH = COMP_DIR / "manifest.json"
BUNDLE_TAR_PATH = COMP_DIR / "kindle_bundle.tar.gz"
BUNDLE_META_PATH = COMP_DIR / "kindle_bundle.json"

PROTECTED_FILES = frozenset({"config.sh", "ha_profiles.json", "gestures.json", "autostart", ".env", ".env.example"})
ALLOWED_FILE_RE = re.compile(
    r"^(?:config\.xml|menu\.json|bin/[A-Za-z0-9_.-]+\.(?:py|sh)|fonts/[A-Za-z0-9_.-]+\.(?:ttf|otf))$"
)
TEXT_EXTS = frozenset({".py", ".sh", ".json", ".xml"})


def collect_extension_files(ext_dir: Path = EXT_DIR) -> List[Tuple[str, bytes]]:
    """Return sorted (relative_posix_path, normalized_bytes) for all bundleable Kindle files."""
    items: List[Tuple[str, bytes]] = []
    for root, dirs, files in os.walk(ext_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for fname in sorted(files):
            full = Path(root) / fname
            rel = full.relative_to(ext_dir).as_posix()
            if rel in PROTECTED_FILES or fname in PROTECTED_FILES:
                continue
            if not ALLOWED_FILE_RE.fullmatch(rel):
                continue
            data = full.read_bytes()
            if full.suffix.lower() in TEXT_EXTS:
                data = data.replace(b"\r\n", b"\n")
            items.append((rel, data))
    items.sort(key=lambda pair: pair[0])
    return items


def build_bundle_bytes(ext_dir: Path = EXT_DIR) -> Tuple[bytes, List[str]]:
    """Build deterministic .tar.gz bytes and return (tar_gz_bytes, file_list)."""
    items = collect_extension_files(ext_dir)
    if not any(rel == "bin/touch_dashboard.py" for rel, _ in items):
        raise RuntimeError(f"Core file bin/touch_dashboard.py not found in {ext_dir}")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for rel, data in items:
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = 0o755 if rel.endswith(".sh") else 0o644
            tf.addfile(info, io.BytesIO(data))

    gz_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buf, mtime=0) as gz:
        gz.write(tar_buf.getvalue())

    return gz_buf.getvalue(), [rel for rel, _ in items]


def write_bundle(
    ext_dir: Path = EXT_DIR,
    manifest_path: Path = MANIFEST_PATH,
    tar_out: Path = BUNDLE_TAR_PATH,
    meta_out: Path = BUNDLE_META_PATH,
) -> Dict[str, object]:
    """Write kindle_bundle.tar.gz and kindle_bundle.json and return metadata dict."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = str(manifest["version"]).strip()
    tar_gz, file_list = build_bundle_bytes(ext_dir)
    sha256_hex = hashlib.sha256(tar_gz).hexdigest()

    tar_out.write_bytes(tar_gz)
    meta: Dict[str, object] = {
        "version": version,
        "sha256": sha256_hex,
        "size": len(tar_gz),
        "files": file_list,
    }
    meta_out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def main() -> int:
    meta = write_bundle()
    print(
        f"Built {BUNDLE_TAR_PATH.name} v{meta['version']} "
        f"({meta['size']} bytes, {len(meta['files'])} files, sha256={str(meta['sha256'])[:12]}...)"  # type: ignore[arg-type]
    )
    if "--no-previews" not in sys.argv[1:]:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import render_previews  # noqa: PLC0415

        preview_dir = REPO_ROOT / "docs" / "previews"
        files = render_previews.render_all_previews(str(preview_dir))
        print(f"Rendered {len(files)} PNG previews into {preview_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
