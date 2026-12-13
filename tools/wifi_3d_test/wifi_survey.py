#!/usr/bin/env python3
"""Kindle-side burst5_tsf Wi-Fi survey daemon for 3D positioning tests."""
import argparse
import json
import os
import signal
import statistics
import subprocess
import time

OUT_FILE = "/tmp/wifi_survey.jsonl"
PID_FILE = "/tmp/wifi_survey.pid"
ROOM_FILE = "/tmp/wifi_survey_room.txt"
INTERVAL_SEC = 15.0
MAX_HOURS = 12.0
BURST_COUNT = 5
SCAN_WAIT_SEC = 0.75
FRESH_MAX_AGE = 2

running = True


def handle_sig(_s, _f):
    global running
    running = False


signal.signal(signal.SIGTERM, handle_sig)
signal.signal(signal.SIGINT, handle_sig)


def cmd_out(args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def read_sys(path):
    try:
        with open(path, "r", encoding="ascii", errors="ignore") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def to_int(v):
    try:
        return int(v)
    except Exception:
        return None


def fix_rssi(v):
    if v is None:
        return None
    if v > 0:
        v -= 256
    return v if -110 <= v <= -5 else None


def parse_kv(txt):
    d = {}
    for line in txt.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def read_bss_entries():
    scan_raw = cmd_out(["wpa_cli", "-i", "wlan0", "scan_results"])
    bssids = []
    for line in scan_raw.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) >= 3:
            b = parts[0].strip().lower()
            if b:
                bssids.append(b)
    if not bssids:
        return []
    inp = "\n".join("bss " + b for b in bssids) + "\nquit\n"
    try:
        p = subprocess.Popen(
            ["wpa_cli", "-i", "wlan0"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        out, _ = p.communicate(inp.encode("ascii"), timeout=4)
        txt = out.decode("utf-8", errors="ignore")
    except Exception:
        return []

    entries = []
    cur = {}
    for raw in txt.splitlines():
        line = raw.strip()
        if line.startswith("> "):
            line = line[2:].strip()
        if line.startswith("id="):
            if "bssid" in cur:
                entries.append(cur)
            cur = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            if k in ("bssid", "freq", "level", "age", "tsf", "ssid"):
                cur[k] = v.strip()
    if "bssid" in cur:
        entries.append(cur)

    cleaned = []
    for e in entries:
        b = e.get("bssid", "").lower()
        raw_lvl = to_int(e.get("level"))
        rssi = fix_rssi(raw_lvl)
        age = to_int(e.get("age"))
        freq = to_int(e.get("freq")) or 0
        if not b or rssi is None or age is None:
            continue
        cleaned.append({
            "bssid": b,
            "freq": freq,
            "rssi": rssi,
            "raw_rssi": raw_lvl,
            "age": age,
            "tsf": e.get("tsf", ""),
            "ssid": e.get("ssid", ""),
        })
    return cleaned


def trigger_scan():
    ret = cmd_out(["wpa_cli", "-i", "wlan0", "scan"]).strip()
    if "BUSY" in ret:
        time.sleep(0.40)
        ret = cmd_out(["wpa_cli", "-i", "wlan0", "scan"]).strip()
    time.sleep(SCAN_WAIT_SEC)
    return ret


def sample_burst(seq):
    t0 = time.time()
    burst_agg = {}
    seen_tsf = {}
    scan1_fresh = []
    scan1_total = 0
    scan1_stale = 0
    conn_samples = []
    scan_rets = []

    for idx in range(BURST_COUNT):
        ret = trigger_scan()
        scan_rets.append(ret)
        ents = read_bss_entries()
        fresh = [e for e in ents if e["age"] <= FRESH_MAX_AGE]
        stale = [e for e in ents if e["age"] > FRESH_MAX_AGE]
        if idx == 0:
            scan1_total = len(ents)
            scan1_stale = len(stale)
            scan1_fresh = [
                {"bssid": e["bssid"], "freq": e["freq"], "rssi": e["rssi"], "ssid": e["ssid"]}
                for e in sorted(fresh, key=lambda x: -x["rssi"])
            ]
        for e in fresh:
            b = e["bssid"]
            tsf = e.get("tsf", "")
            if tsf and seen_tsf.get(b) == tsf:
                continue
            seen_tsf[b] = tsf
            if b not in burst_agg:
                burst_agg[b] = {"bssid": b, "freq": e["freq"], "ssid": e["ssid"], "rssis": [], "raws": []}
            burst_agg[b]["rssis"].append(e["rssi"])
            if e["raw_rssi"] != e["rssi"]:
                burst_agg[b]["raws"].append(e["raw_rssi"])
            if e["ssid"] and not burst_agg[b]["ssid"]:
                burst_agg[b]["ssid"] = e["ssid"]

        sig = parse_kv(cmd_out(["wpa_cli", "-i", "wlan0", "signal_poll"]))
        cr = fix_rssi(to_int(sig.get("RSSI")))
        if cr is not None:
            conn_samples.append((cr, to_int(sig.get("LINKSPEED"))))

    st = parse_kv(cmd_out(["wpa_cli", "-i", "wlan0", "status"]))
    aps = []
    for item in burst_agg.values():
        vs = item["rssis"]
        rec_ap = {
            "bssid": item["bssid"],
            "freq": item["freq"],
            "rssi": round(statistics.median(vs), 1),
            "min_rssi": min(vs),
            "max_rssi": max(vs),
            "hits": len(vs),
            "ssid": item["ssid"],
        }
        if item["raws"]:
            rec_ap["wrapped_raw"] = item["raws"]
        aps.append(rec_ap)
    aps.sort(key=lambda x: -x["rssi"])

    conn_rssi = round(statistics.median([x[0] for x in conn_samples]), 1) if conn_samples else None
    linkspeed = conn_samples[-1][1] if conn_samples else None

    batt = {
        "pct": to_int(read_sys("/sys/class/power_supply/max77696-battery/capacity")),
        "mv": to_int(read_sys("/sys/class/power_supply/max77696-battery/voltage_now")),
        "ma": to_int(read_sys("/sys/class/power_supply/max77696-battery/current_now")),
        "mah": to_int(read_sys("/sys/class/power_supply/max77696-battery/charge_now")),
        "temp_f": to_int(read_sys("/sys/class/power_supply/max77696-battery/temp")),
        "charger_present": to_int(read_sys("/sys/class/power_supply/max77696-charger/present")),
    }

    return {
        "seq": seq,
        "mode": "burst5_tsf",
        "ts": round(time.time(), 2),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dur_s": round(time.time() - t0, 2),
        "room": read_sys(ROOM_FILE),
        "connected": {
            "bssid": st.get("bssid", "").lower(),
            "ssid": st.get("ssid", ""),
            "rssi": conn_rssi,
            "rssi_burst": [x[0] for x in conn_samples],
            "linkspeed": linkspeed,
        },
        "ap_count": len(aps),
        "scan1_fresh_count": len(scan1_fresh),
        "scan1_stale_count": scan1_stale,
        "scan1_total_count": scan1_total,
        "scan_rets": scan_rets,
        "aps": aps,
        "scan1_fresh": scan1_fresh,
        "battery": batt,
    }


def get_last_seq(out_file):
    last = 0
    if os.path.exists(out_file):
        try:
            with open(out_file, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        s = int(json.loads(line).get("seq", 0))
                        if s > last:
                            last = s
                    except Exception:
                        pass
        except Exception:
            pass
    return last


def main():
    parser = argparse.ArgumentParser(description="Kindle burst5_tsf Wi-Fi survey daemon")
    parser.add_argument("--out", default=OUT_FILE, help="Output JSONL file on Kindle")
    parser.add_argument("--interval", type=float, default=INTERVAL_SEC, help="Sample interval in seconds")
    parser.add_argument("--hours", type=float, default=MAX_HOURS, help="Max runtime in hours")
    args = parser.parse_args()

    with open(PID_FILE, "w", encoding="ascii") as pf:
        pf.write(str(os.getpid()))
    end_ts = time.time() + args.hours * 3600.0
    seq = get_last_seq(args.out)
    try:
        with open(args.out, "a", encoding="utf-8") as out_f:
            while running and time.time() < end_ts:
                t_start = time.time()
                seq += 1
                rec = sample_burst(seq)
                out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out_f.flush()
                rem = args.interval - (time.time() - t_start)
                if rem > 0 and running:
                    time.sleep(rem)
    finally:
        try:
            if os.path.exists(PID_FILE):
                os.remove(PID_FILE)
        except Exception:
            pass


if __name__ == "__main__":
    main()
