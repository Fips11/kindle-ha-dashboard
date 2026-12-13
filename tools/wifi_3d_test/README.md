# Wi-Fi 3D Positioning & Calibration Test Tool

Standalone test & calibration workbench for Kindle `burst5_tsf` 3D Wi-Fi positioning (no secrets or SSIDs/BSSIDs stored in Git).

## Components

- `wifi_survey.py` — Runs on the Kindle (`burst5_tsf`: 5× `wpa_cli scan` + `wpa_cli bss` filtered to `age <= 2s` + TSF deduplication + `ath6kl` unsigned-byte RSSI wraparound fix).
- `wifi_3d_server.py` — Local HTTP server (`http://127.0.0.1:8765`) that polls the Kindle JSONL via `scp`, segments static dwell spots, computes **Huber + soft-missing** RF distances, **direct full-RF anchor optimization**, **Hybrid 3D Ridge Affine + auto-sigma full-RF RBF residual warp**, estimates 3D AP positions, and serves the rotatable 3D map & calibration UI.
- `benchmark_algo.py` — Offline benchmark suite to compare distance metrics, anchor geometry, within-spot scatter, and Leave-One-Spot-Out (LOSO) 3D/height errors on local survey data.
- `tests/test_wifi_3d.py` — Automated unit tests for RSSI wraparound normalization, Huber soft-missing distance, direct full-RF + Hybrid RBF 3D calibration, plane building, and full `analyze_rows` pipeline.

## Quick Start

1. Copy & start the survey daemon on your Kindle:
   ```sh
   scp tools/wifi_3d_test/wifi_survey.py root@<KINDLE_IP>:/tmp/wifi_survey.py
   ssh root@<KINDLE_IP> "nohup python3 /tmp/wifi_survey.py >/tmp/wifi_survey.log 2>&1 &"
   ```
2. Start the local 3D UI server:
   ```sh
   python tools/wifi_3d_test/wifi_3d_server.py --kindle root@<KINDLE_IP>
   ```
   *(Or set `KINDLE_HOST=root@<KINDLE_IP>` in the environment.)*
3. Open `http://127.0.0.1:8765` in your browser to inspect the 3D map, set spot heights (`h`), record 360° sweeps, and add reference distances (`m`).

Local scan logs (`*.jsonl`) and calibration files (`learned_spots*.json`) are gitignored under `tools/wifi_3d_test/data/`.
