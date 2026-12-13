#!/usr/bin/env python3
"""Precision 3D Metric Live Wi-Fi Positioning Stream Server (burst5_tsf, exact 3D height+distance calibration)."""
import argparse
import http.server
import json
import math
import os
import statistics
import subprocess
import threading
import time
import urllib.parse
from collections import Counter, defaultdict

HOST = "127.0.0.1"
PORT = 8765
KINDLE_HOST = os.environ.get("KINDLE_HOST", "")
REMOTE_FILE = "/tmp/wifi_survey.jsonl"
ACTIVE_MODE = "burst5_tsf"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LOCAL_CACHE = os.path.join(DATA_DIR, "wifi_survey_live.jsonl")
LEARNED_FILE = os.path.join(DATA_DIR, "learned_spots_b5.json")

state_lock = threading.Lock()
raw_rows_cache = []
config = {"thresh": 5.4, "planes_mode": "auto"}
learned_spots = {}
spot_heights = {}  # {"Spot 1": 0.75, ...}
meter_links = []   # [{"a": "Spot 1", "b": "Spot 2", "meters": 3.3}, ...]
record_job = {"active": False, "name": "", "end_ts": 0.0, "last_seq": 0, "added": 0}
latest_payload = {"status": "initializing", "points": [], "aps": [], "ap_positions": [], "spots": [], "planes": []}


def load_learned():
    global learned_spots, spot_heights, meter_links
    if os.path.exists(LEARNED_FILE):
        try:
            with open(LEARNED_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                learned_spots = data.get("spots", {})
                spot_heights = data.get("heights", {})
                meter_links = data.get("links", [])
        except Exception:
            learned_spots, spot_heights, meter_links = {}, {}, []


def save_learned():
    try:
        with open(LEARNED_FILE, "w", encoding="utf-8") as fh:
            json.dump(
                {"spots": learned_spots, "heights": spot_heights, "links": meter_links},
                fh, ensure_ascii=False, indent=2,
            )
    except Exception:
        pass


def phys_key(bssid, freq):
    p = [int(x, 16) for x in bssid.lower().split(":")]
    return f"{freq}:{p[1]:02x}:{p[2]:02x}:{p[3]:02x}:{p[4]:02x}"


def fix_rssi(v):
    if v is None:
        return None
    if v > 0:
        v -= 256
    return v if -105 <= v <= -10 else None


def dist_prec(v1, v2, stable_aps=None, floor=-92.0, delta=7.0):
    """Robust Huber + soft-missing weighted distance tuned for burst5_tsf scans."""
    if stable_aps is not None:
        k1 = {k: v for k, v in v1.items() if k in stable_aps}
        k2 = {k: v for k, v in v2.items() if k in stable_aps}
    else:
        k1, k2 = v1, v2
    keys = set(k1) | set(k2)
    if not keys:
        return 0.0
    loss_sum, w_sum = 0.0, 0.0
    for k in keys:
        in1, in2 = k in k1, k in k2
        a = k1.get(k, floor)
        b = k2.get(k, floor)
        w = max(0.30, min(1.0, (max(a, b) - floor) / 30.0))
        if in1 and in2:
            d = min(20.0, abs(a - b))
        else:
            present = a if in1 else b
            miss_scale = max(0.25, min(1.0, (present - (floor + 3.0)) / 14.0))
            w *= miss_scale
            d = min(16.0, max(0.0, present - floor))
        h_loss = (d * d) if d <= delta else (2.0 * delta * d - delta * delta)
        loss_sum += w * h_loss
        w_sum += w
    return math.sqrt(loss_sum / (w_sum or 1.0))


def power_iter(mat, seed=1.0, iters=36):
    m = len(mat)
    v = [math.sin((i + 1.0) * seed + 0.7) for i in range(m)]
    nv = math.sqrt(sum(x * x for x in v)) or 1.0
    v = [x / nv for x in v]
    for _ in range(iters):
        w = [sum(mat[i][j] * v[j] for j in range(m)) for i in range(m)]
        nm = math.sqrt(sum(x * x for x in w)) or 1.0
        v = [x / nm for x in w]
    lam = sum(v[i] * sum(mat[i][j] * v[j] for j in range(m)) for i in range(m))
    return v, max(0.0, lam)


def compute_mds_3d(svecs, stable_aps):
    """Exact 3D Classical MDS up to 240 points; Landmark Nystroem 3D MDS beyond 240."""
    n = len(svecs)
    if n <= 1:
        return [(0.0, 0.0, 0.0)] * n, [[0.0] * n for _ in range(n)], list(range(n)), [0.0, 0.0, 0.0]

    if n <= 240:
        lm_idx = list(range(n))
    else:
        step = (n - 1) / 179.0
        lm_idx = sorted(set(int(round(i * step)) for i in range(180)))

    m = len(lm_idx)
    D_lm = [[0.0] * m for _ in range(m)]
    for a in range(m):
        va = svecs[lm_idx[a]]
        for b in range(a + 1, m):
            d = dist_prec(va, svecs[lm_idx[b]], stable_aps)
            D_lm[a][b] = D_lm[b][a] = d

    D2 = [[D_lm[i][j] ** 2 for j in range(m)] for i in range(m)]
    row_m = [sum(r) / m for r in D2]
    tot_m = sum(row_m) / m
    B = [[-0.5 * (D2[i][j] - row_m[i] - row_m[j] + tot_m) for j in range(m)] for i in range(m)]

    vecs, lams = [], []
    Bm = [r[:] for r in B]
    for seed in (1.0, 1.7, 2.3):
        v, l = power_iter(Bm, seed=seed)
        if v[0] > 0:
            v = [-x for x in v]
        vecs.append(v)
        lams.append(l)
        Bm = [[Bm[i][j] - l * v[i] * v[j] for j in range(m)] for i in range(m)]

    scales = [math.sqrt(l) if l > 1e-9 else 0.0 for l in lams]
    lm_coords = [(vecs[0][i] * scales[0], vecs[1][i] * scales[1], vecs[2][i] * scales[2]) for i in range(m)]

    if m == n:
        return [(round(x, 4), round(y, 4), round(z, 4)) for x, y, z in lm_coords], D_lm, lm_idx, lams

    lm_set = {idx: pos for pos, idx in enumerate(lm_idx)}
    coords = []
    for i in range(n):
        if i in lm_set:
            x, y, z = lm_coords[lm_set[i]]
            coords.append((round(x, 4), round(y, 4), round(z, 4)))
        else:
            vi = svecs[i]
            ds2 = [dist_prec(vi, svecs[lm_idx[j]], stable_aps) ** 2 for j in range(m)]
            out_c = []
            for d_i in range(3):
                val = -0.5 * sum((ds2[j] - row_m[j]) * vecs[d_i][j] for j in range(m)) / scales[d_i] if scales[d_i] > 1e-9 else 0.0
                out_c.append(round(val, 4))
            coords.append(tuple(out_c))
    return coords, D_lm, lm_idx, lams


def solve_linear(A, b):
    """Gaussian elimination with partial pivoting for small dense systems."""
    m = len(b)
    M = [A[i][:] + [b[i]] for i in range(m)]
    for col in range(m):
        piv = max(range(col, m), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        if abs(M[col][col]) < 1e-10:
            return [0.0] * m
        for r in range(col + 1, m):
            f = M[r][col] / M[col][col]
            for c in range(col, m + 1):
                M[r][c] -= f * M[col][c]
    x = [0.0] * m
    for r in range(m - 1, -1, -1):
        x[r] = (M[r][m] - sum(M[r][c] * x[c] for c in range(r + 1, m))) / M[r][r]
    return x


def solve_4x4(A, b):
    return solve_linear(A, b)


def agg_cluster(D, thresh):
    m = len(D)
    clusters = [[i] for i in range(m)]
    cd = [row[:] for row in D]
    while len(clusters) > 1:
        best_d, bi, bj = 1e9, -1, -1
        for a in range(len(clusters)):
            ca = cd[a]
            for b in range(a + 1, len(clusters)):
                if ca[b] < best_d:
                    best_d, bi, bj = ca[b], a, b
        if best_d > thresh:
            break
        na, nb = len(clusters[bi]), len(clusters[bj])
        clusters[bi] = clusters[bi] + clusters[bj]
        for k in range(len(clusters)):
            if k != bi and k != bj:
                nd = max(cd[bi][k], cd[bj][k])
                cd[bi][k] = cd[k][bi] = nd
        clusters.pop(bj)
        cd.pop(bj)
        for row in cd:
            row.pop(bj)
    clusters.sort(key=lambda c: c[0])
    labels = [0] * m
    for cid, c in enumerate(clusters, 1):
        for i in c:
            labels[i] = cid
    return clusters, labels


def apply_hysteresis(seq_labels, hyst=2):
    out = []
    cur, pend, pcnt = None, None, 0
    for x in seq_labels:
        if cur is None:
            cur = x
        elif x == cur:
            pend, pcnt = None, 0
        else:
            if pend == x:
                pcnt += 1
            else:
                pend, pcnt = x, 1
            if pcnt >= hyst:
                cur, pend, pcnt = x, None, 0
        out.append(cur)
    return out


def clean_and_renumber_spots(labels, coords_rf, min_size=4):
    """Merge tiny transition clusters (<min_size) into nearest major cluster & number consecutively 1..K."""
    counts = Counter(labels)
    majors = [cid for cid, cnt in counts.items() if cnt >= min_size]
    if majors:
        mc = {}
        for cid in majors:
            idxs = [i for i, x in enumerate(labels) if x == cid]
            mc[cid] = (
                statistics.mean(coords_rf[i][0] for i in idxs),
                statistics.mean(coords_rf[i][1] for i in idxs),
                statistics.mean(coords_rf[i][2] for i in idxs),
            )
        merged = []
        for i, cid in enumerate(labels):
            if cid in mc:
                merged.append(cid)
            else:
                p = coords_rf[i]
                best = min(majors, key=lambda m: sum((p[d] - mc[m][d]) ** 2 for d in range(3)))
                merged.append(best)
    else:
        merged = list(labels)

    order = []
    for cid in merged:
        if cid not in order:
            order.append(cid)
    remap = {old: new for new, old in enumerate(order, 1)}
    return [remap[c] for c in merged]


def align_rf_to_real_meters_3d(coords_rf, rf_anchors, heights_map, links_list, spot_vecs=None, query_vecs=None, stable_aps=None):
    """
    Two-stage Hybrid 3D Metric Calibration:
    1) Solve exact 3D meter anchor coordinates honoring exact heights h_k and exact measured distances d_ij,
       using direct full-dimensional RF distances (when spot_vecs provided) to preserve unmeasured geometry.
    2) Fit a global Ridge-regularized 3D affine transform (RF-MDS -> real meters) PLUS an auto-scaled
       full-RF Gaussian RBF Kernel Ridge residual warp so non-linear indoor attenuation (walls/floors)
       is accurately corrected while preserving smooth extrapolation outside the calibrated hull.
    """
    names = sorted(rf_anchors.keys(), key=lambda s: (int(s.split()[-1]) if s.split()[-1].isdigit() else 9999, s))
    known_d = {}
    for lnk in links_list:
        a, b = lnk.get("a"), lnk.get("b")
        m = float(lnk.get("meters", 0) or 0)
        if a in rf_anchors and b in rf_anchors and a != b and m > 0:
            known_d[(a, b)] = known_d[(b, a)] = m

    # Pairwise RF distances between anchors (prefer direct full-RF space over 3D MDS compression)
    use_direct_rf = bool(spot_vecs and all(p in spot_vecs for p in names))
    rf_d = {}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if use_direct_rf:
                d = dist_prec(spot_vecs[a], spot_vecs[b], stable_aps)
            else:
                ca, cb = rf_anchors[a], rf_anchors[b]
                d = math.sqrt(sum((ca[k] - cb[k]) ** 2 for k in range(3)))
            rf_d[(a, b)] = rf_d[(b, a)] = d

    # Estimate baseline isotropic scale s0 (meters per RF unit)
    num_s, den_s = 0.0, 0.0
    for (a, b), dm in known_d.items():
        if a < b and rf_d.get((a, b), 0) > 0.05:
            num_s += rf_d[(a, b)] * dm
            den_s += rf_d[(a, b)] ** 2
    s0 = (num_s / den_s) if den_s > 0 else 0.50
    calibrated_dist = den_s > 0

    # Anchors with known height
    known_h_names = [p for p in names if p in heights_map]
    calibrated_h = len(known_h_names) >= 2

    if len(names) >= 3 and (calibrated_dist or calibrated_h):
        default_h = statistics.mean(heights_map[p] for p in known_h_names) if known_h_names else 1.0
        pos = {
            p: [
                rf_anchors[p][0] * s0,
                rf_anchors[p][1] * s0,
                float(heights_map[p]) if p in heights_map else (default_h + rf_anchors[p][2] * s0 * 0.4),
            ]
            for p in names
        }
        # Optimize XY (and unknown Z if any) so measured 3D edges match to ~cm precision
        lr = 0.0020
        w_unmeas = 1.4 if use_direct_rf else 1.0
        for _ in range(1100):
            grads = {p: [0.0, 0.0, 0.0] for p in names}
            for i in range(len(names)):
                for j in range(i + 1, len(names)):
                    a, b = names[i], names[j]
                    pa, pb = pos[a], pos[b]
                    dx, dy, dz = pa[0] - pb[0], pa[1] - pb[1], pa[2] - pb[2]
                    cur_d = math.sqrt(dx * dx + dy * dy + dz * dz) or 1e-6
                    if (a, b) in known_d:
                        tgt, w = known_d[(a, b)], 95.0
                    else:
                        tgt, w = max(0.35, rf_d.get((a, b), 1.0) * s0), w_unmeas
                    err = cur_d - tgt
                    g = 2.0 * w * err / cur_d
                    grads[a][0] += g * dx
                    grads[a][1] += g * dy
                    grads[b][0] -= g * dx
                    grads[b][1] -= g * dy
                    if a not in heights_map:
                        grads[a][2] += g * dz
                    if b not in heights_map:
                        grads[b][2] -= g * dz
            for p in names:
                pos[p][0] -= lr * grads[p][0]
                pos[p][1] -= lr * grads[p][1]
                if p not in heights_map:
                    pos[p][2] -= lr * grads[p][2]

        # Canonical horizontal frame: first anchor at (0, 0), second anchor along +X
        p0 = names[0]
        x0, y0 = pos[p0][0], pos[p0][1]
        for p in names:
            pos[p][0] -= x0
            pos[p][1] -= y0
        if len(names) >= 2:
            p1 = names[1]
            ang = math.atan2(pos[p1][1], pos[p1][0])
            ca, sa = math.cos(-ang), math.sin(-ang)
            for p in names:
                rx = pos[p][0] * ca - pos[p][1] * sa
                ry = pos[p][0] * sa + pos[p][1] * ca
                pos[p][0], pos[p][1] = rx, ry

        # Fit Ridge-regularized 3D Affine Transform RF-MDS -> Real Meters (x_m, y_m, h_m)
        U = [[rf_anchors[p][0], rf_anchors[p][1], rf_anchors[p][2], 1.0] for p in names]
        Y = [pos[p] for p in names]
        ridge = 0.12 if len(names) >= 4 else 0.35
        A = [[sum(U[r][a] * U[r][b] for r in range(len(U))) for b in range(4)] for a in range(4)]
        for d_i in range(3):
            A[d_i][d_i] += ridge
        W = [[0.0] * 3 for _ in range(4)]
        for col in range(3):
            bvec = [sum(U[r][a] * Y[r][col] for r in range(len(U))) for a in range(4)]
            sol = solve_4x4(A, bvec)
            for a in range(4):
                W[a][col] = sol[a]

        # Optional Stage 2b: Full-RF RBF Kernel Ridge Residual Correction (non-linear indoor warp)
        use_rbf = bool(use_direct_rf and query_vecs is not None and len(query_vecs) == len(coords_rf) and len(names) >= 4)
        alphas = None
        inv2s2 = 0.0
        if use_rbf:
            pair_ds = [rf_d[(names[i], names[j])] for i in range(len(names)) for j in range(i + 1, len(names))]
            med_d = statistics.median(pair_ds) if pair_ds else 7.5
            sigma = max(3.5, min(8.0, 0.65 * med_d))
            lam = 0.06
            inv2s2 = 1.0 / (2.0 * sigma * sigma)
            m = len(names)
            K = [[0.0] * m for _ in range(m)]
            for i in range(m):
                K[i][i] = 1.0 + lam
                for j in range(i + 1, m):
                    d = rf_d[(names[i], names[j])]
                    K[i][j] = K[j][i] = math.exp(-(d * d) * inv2s2)
            res = []
            for r_i, p in enumerate(names):
                u = U[r_i]
                aff = [sum(u[a] * W[a][c] for a in range(4)) for c in range(3)]
                res.append([pos[p][c] - aff[c] for c in range(3)])
            alphas = [solve_linear(K, [res[i][c] for i in range(m)]) for c in range(3)]

        coords_m = []
        for idx_u, u in enumerate(coords_rf):
            v = [u[0], u[1], u[2], 1.0]
            xm = sum(v[a] * W[a][0] for a in range(4))
            ym = sum(v[a] * W[a][1] for a in range(4))
            zm = sum(v[a] * W[a][2] for a in range(4))
            if alphas is not None:
                qv = query_vecs[idx_u]
                ks = [math.exp(-(dist_prec(qv, spot_vecs[p], stable_aps) ** 2) * inv2s2) for p in names]
                xm += sum(ks[i] * alphas[0][i] for i in range(len(names)))
                ym += sum(ks[i] * alphas[1][i] for i in range(len(names)))
                zm += sum(ks[i] * alphas[2][i] for i in range(len(names)))
            coords_m.append((round(xm, 3), round(ym, 3), round(zm, 3)))

        anchor_m = {p: (round(pos[p][0], 3), round(pos[p][1], 3), round(pos[p][2], 3)) for p in names}

        # Calibration fit diagnostics (True vs Solved edge errors)
        cal_edges = []
        for lnk in links_list:
            a, b = lnk.get("a"), lnk.get("b")
            dm_true = float(lnk.get("meters", 0) or 0)
            if a in anchor_m and b in anchor_m and dm_true > 0:
                pa, pb = anchor_m[a], anchor_m[b]
                dm_fit = math.sqrt(sum((pa[k] - pb[k]) ** 2 for k in range(3)))
                cal_edges.append({
                    "a": a, "b": b, "true_m": round(dm_true, 2), "fit_m": round(dm_fit, 2),
                    "ax": pa[0], "ay": pa[1], "az": pa[2],
                    "bx": pb[0], "by": pb[1], "bz": pb[2],
                })
        return coords_m, anchor_m, cal_edges, True, calibrated_h, round(s0, 3)

    # Fallback: simple isotropic meter scaling when <3 anchors or uncalibrated
    base_h = float(heights_map[known_h_names[0]]) if known_h_names else 1.0
    coords_m = [(round(c[0] * s0, 3), round(c[1] * s0, 3), round(base_h + c[2] * s0, 3)) for c in coords_rf]
    anchor_m = {p: (round(c[0] * s0, 3), round(c[1] * s0, 3), round(base_h + c[2] * s0, 3)) for p, c in rf_anchors.items()}
    return coords_m, anchor_m, [], calibrated_dist, calibrated_h, round(s0, 3)


def estimate_ap_positions_3d_meters(coords_m, svecs, ap_counts, ap_name_fn):
    """Estimate 3D AP positions directly in real meter space (x_m, y_m, h_m)."""
    n = len(coords_m)
    if n < 5:
        return []
    cx_m = statistics.mean(c[0] for c in coords_m)
    cy_m = statistics.mean(c[1] for c in coords_m)
    cz_m = statistics.mean(c[2] for c in coords_m)
    radius = max(1.2, math.sqrt(statistics.mean((c[0] - cx_m) ** 2 + (c[1] - cy_m) ** 2 for c in coords_m)))
    min_obs = max(4, int(n * 0.10))
    cand_aps = [k for k, c in ap_counts.most_common(14) if c >= min_obs]
    results = []
    for k in cand_aps:
        obs = [(coords_m[i], svecs[i][k]) for i in range(n) if k in svecs[i]]
        if len(obs) < 4:
            continue
        rmax = max(r for _, r in obs)
        rmed = statistics.median(r for _, r in obs)
        ws = [10.0 ** ((r - rmax) / 8.0) for _, r in obs]
        sw = sum(ws) or 1.0
        px = sum(c[0] * w for (c, _), w in zip(obs, ws)) / sw
        py = sum(c[1] * w for (c, _), w in zip(obs, ws)) / sw
        pz = sum(c[2] * w for (c, _), w in zip(obs, ws)) / sw

        ys = [svecs[i].get(k, -93.0) for i in range(n)]
        ym = statistics.mean(ys)
        A = [[0.0] * 4 for _ in range(4)]
        bv = [0.0] * 4
        for i in range(n):
            row = [1.0, coords_m[i][0] - cx_m, coords_m[i][1] - cy_m, coords_m[i][2] - cz_m]
            for a in range(4):
                bv[a] += row[a] * ys[i]
                for b in range(4):
                    A[a][b] += row[a] * row[b]
        ridge_xy = max(1.5, 0.25 * n * (radius ** 2) * 0.15)
        ridge_z = max(2.5, ridge_xy * 2.0)  # stronger Z regularization since indoor Z span is smaller
        A[1][1] += ridge_xy
        A[2][2] += ridge_xy
        A[3][3] += ridge_z
        coef = solve_4x4(A, bv)
        gx, gy, gz = coef[1], coef[2], coef[3]
        gnorm = math.sqrt(gx * gx + gy * gy + gz * gz)
        ss_tot = sum((y - ym) ** 2 for y in ys) or 1e-9
        ss_res = sum(
            (ys[i] - (coef[0] + gx * (coords_m[i][0] - cx_m) + gy * (coords_m[i][1] - cy_m) + gz * (coords_m[i][2] - cz_m))) ** 2
            for i in range(n)
        )
        r2 = max(0.0, 1.0 - ss_res / ss_tot)
        if r2 < 0.18 and len(results) >= 5:
            continue

        # Extrapolate outward in meters proportional to remaining attenuation at rmax (capped neatly for visualization)
        out_m = max(0.4, min(3.8, (-42.0 - rmax) / 14.0)) * (0.45 + 0.55 * r2)
        if gnorm > 1e-6:
            ax = px + (gx / gnorm) * out_m
            ay = py + (gy / gnorm) * out_m
            az = max(-2.0, min(5.0, pz + (gz / gnorm) * out_m * 0.45))
        else:
            ax, ay, az = px, py, pz

        est_m = round(10.0 ** ((-38.0 - rmax) / 28.0), 1)
        results.append({
            "key": k,
            "name": ap_name_fn(k),
            "x": round(ax, 2),
            "y": round(ay, 2),
            "z": round(az, 2),
            "rmax": round(rmax, 1),
            "rmed": round(rmed, 1),
            "r2": round(r2, 2),
            "seen": len(obs),
            "est_m": est_m,
        })
    results.sort(key=lambda a: (-a["r2"], -a["rmax"]))
    return results[:8]


def build_metric_planes(coords_m, spot_summaries, heights_map, mode="auto"):
    """Build crisp horizontal planes in real meters (including Boden h=0.00m + merged height levels)."""
    n = len(coords_m)
    zs = [c[2] for c in coords_m]
    if not zs:
        return [{"id": 0, "label": "Boden (0,00 m)", "z": 0.0, "count": 0, "is_floor": True}], [0] * n, {"quality": "—"}

    # Always include Boden (0.00 m) as reference floor
    planes = [{"id": 0, "label": "Boden (0,00 m)", "z": 0.0, "count": 0, "is_floor": True}]

    if mode == "auto" and heights_map:
        # Cluster known spot heights within 0.18 m into clean horizontal planes (e.g. 0.75m, 1.47m, 2.23m)
        items = sorted((float(h), name) for name, h in heights_map.items() if any(f"Spot {s['id']}" == name for s in spot_summaries))
        groups = []
        for h, name in items:
            if groups and abs(h - groups[-1]["h_avg"]) <= 0.18:
                groups[-1]["hs"].append(h)
                groups[-1]["names"].append(name)
                groups[-1]["h_avg"] = statistics.mean(groups[-1]["hs"])
            else:
                groups.append({"hs": [h], "names": [name], "h_avg": h})
        for idx, g in enumerate(groups, 1):
            hz = round(g["h_avg"], 2)
            lbl = f"Ebene {idx}: {hz:.2f} m ({', '.join(g['names'])})"
            planes.append({"id": idx, "label": lbl, "z": hz, "count": 0, "is_floor": False})
    else:
        k = 1 if mode == "auto" else max(1, min(3, int(mode)))
        s = sorted(zs)
        cents = [s[int((i + 0.5) * len(s) / k)] for i in range(k)]
        for _ in range(12):
            asg = [min(range(k), key=lambda ci: abs(z - cents[ci])) for z in zs]
            for ci in range(k):
                grp = [zs[i] for i in range(n) if asg[i] == ci]
                if grp:
                    cents[ci] = statistics.mean(grp)
        for idx, hz in enumerate(sorted(cents), 1):
            planes.append({"id": idx, "label": f"Ebene {idx}: {hz:.2f} m", "z": round(hz, 2), "count": 0, "is_floor": False})

    # Assign each sample to nearest non-floor plane
    real_planes = [p for p in planes if not p["is_floor"]]
    p_ids = []
    for z in zs:
        best = min(real_planes, key=lambda p: abs(z - p["z"]))
        best["count"] += 1
        p_ids.append(best["id"])

    qual = f"Boden + {len(real_planes)} Höhen-Ebenen (" + ", ".join(f"{p['z']:.2f} m" for p in real_planes) + ")"
    return planes, p_ids, {"quality": qual, "count": len(real_planes)}


def estimate_horizontal_heading(cur_pos, cur_vec, spot_anchor, ap_positions):
    if not ap_positions or not spot_anchor:
        return {"valid": False, "angle_deg": 0.0, "strength": 0.0, "label": "neutral"}
    hx, hy, wsum = 0.0, 0.0, 0.0
    for ap in ap_positions:
        k = ap["key"]
        if k not in cur_vec or k not in spot_anchor:
            continue
        dx = ap["x"] - cur_pos[0]
        dy = ap["y"] - cur_pos[1]
        norm = math.hypot(dx, dy)
        if norm < 0.2:
            continue
        delta = max(-14.0, min(14.0, cur_vec[k] - spot_anchor[k]))
        w = max(0.2, ap["r2"])
        hx += (dx / norm) * delta * w
        hy += (dy / norm) * delta * w
        wsum += w
    if wsum < 0.3:
        return {"valid": False, "angle_deg": 0.0, "strength": 0.0, "label": "neutral"}
    hx /= wsum
    hy /= wsum
    strength = math.hypot(hx, hy)
    angle_deg = (math.degrees(math.atan2(hy, hx)) + 360.0) % 360.0
    sectors = ["O", "NO", "N", "NW", "W", "SW", "S", "SO"]
    sec = sectors[int(((angle_deg + 22.5) % 360.0) // 45.0)]
    valid = strength >= 1.2
    return {
        "valid": valid,
        "angle_deg": round(angle_deg, 0),
        "dx": round(hx / (strength or 1.0), 3),
        "dy": round(hy / (strength or 1.0), 3),
        "strength": round(strength, 2),
        "label": f"{sec} ({int(round(angle_deg))}° rel.)" if valid else "zentriert (ruhig)",
    }


def classify_learned(svec, stable_aps):
    if not learned_spots:
        return None, 99.0, [], 0.0
    scores = []
    for name, info in learned_spots.items():
        protos = info.get("protos", [])
        if not protos:
            continue
        dists = sorted(dist_prec(svec, p, stable_aps) for p in protos)
        best_d = dists[0] if len(dists) == 1 else (0.75 * dists[0] + 0.25 * dists[1])
        scores.append((best_d, name, len(protos)))
    if not scores:
        return None, 99.0, [], 0.0
    scores.sort(key=lambda x: x[0])
    best_d, best_name, _ = scores[0]
    exps = [math.exp(-s[0] / 1.8) for s in scores]
    norm = sum(exps) + math.exp(-5.5 / 1.8)
    conf = round(100.0 * exps[0] / norm, 1)
    ranking = [
        {"name": name, "dist": round(d, 2), "protos": np, "prob": round(100.0 * exps[i] / norm, 1)}
        for i, (d, name, np) in enumerate(scores[:6])
    ]
    label = best_name if best_d <= 5.2 else "Unbekannt"
    return label, round(best_d, 2), ranking, conf


def analyze_rows(all_rows):
    by_seq = {}
    for r in all_rows:
        if r.get("mode") == ACTIVE_MODE:
            by_seq[r["seq"]] = r
    rows = [by_seq[q] for q in sorted(by_seq)]
    dropped = len(all_rows) - len(rows)
    if not rows:
        return {"status": "waiting_burst5", "dropped_legacy": dropped, "points": [], "aps": [], "ap_positions": [], "spots": [], "planes": []}

    ap_ssids = defaultdict(Counter)
    ap_counts = Counter()
    samples = []
    for r in rows:
        by_phys = defaultdict(list)
        hits_phys = defaultdict(int)
        for ap in r.get("aps", []):
            v = fix_rssi(ap.get("rssi"))
            if v is None:
                continue
            k = phys_key(ap["bssid"], ap.get("freq", 0))
            h = max(1, int(ap.get("hits", 1)))
            by_phys[k].extend([v] * h)
            hits_phys[k] += h
            ap_ssids[k][ap.get("ssid", "")] += 1
        vec = {k: round(statistics.median(vs), 1) for k, vs in by_phys.items()}
        for k in vec:
            ap_counts[k] += 1
        samples.append({
            "seq": r["seq"],
            "t": r["iso"][11:],
            "mode": r.get("mode", ACTIVE_MODE),
            "pct": r.get("battery", {}).get("pct"),
            "vec": vec,
            "hits": dict(hits_phys),
            "stale": r.get("scan1_stale_count", 0),
            "s1_fresh": r.get("scan1_fresh_count"),
            "dur": r.get("dur_s", 4.3),
        })

    def ap_name(k):
        ss = [s for s, _ in ap_ssids[k].most_common() if s and "Hotspot" not in s and "Homespot" not in s]
        return (ss[0] if ss else ap_ssids[k].most_common(1)[0][0] or k)[:20]

    min_hits = max(3, min(10, int(len(samples) * 0.03))) if len(samples) >= 15 else 1
    stable_aps = {k for k, c in ap_counts.items() if c >= min_hits} or set(ap_counts.keys())

    # Causal-3 median smoothing (eliminates 1-2 sample glitches while preserving real moves)
    svecs = []
    for i in range(len(samples)):
        sub = samples[max(0, i - 2):i + 1]
        kc = Counter()
        kv = defaultdict(list)
        for w in sub:
            for k, v in w["vec"].items():
                if k in stable_aps:
                    kc[k] += 1
                    kv[k].append(v)
        need = 2 if len(sub) >= 2 else 1
        svecs.append({k: round(statistics.median(vs), 1) for k, vs in kv.items() if kc[k] >= need})

    # Active 360-degree recording
    now = time.time()
    if record_job["active"]:
        latest_seq = samples[-1]["seq"]
        if latest_seq > record_job["last_seq"] and svecs[-1]:
            name = record_job["name"]
            entry = learned_spots.setdefault(name, {"protos": [], "updated": ""})
            cur_v = svecs[-1]
            if not entry["protos"] or min(dist_prec(cur_v, p, stable_aps) for p in entry["protos"]) >= 0.8:
                entry["protos"].append(dict(cur_v))
                if len(entry["protos"]) > 16:
                    entry["protos"] = entry["protos"][-16:]
                record_job["added"] += 1
            entry["updated"] = time.strftime("%H:%M:%S")
            record_job["last_seq"] = latest_seq
            save_learned()
        if now >= record_job["end_ts"]:
            record_job["active"] = False

    # 1. Raw 3D RF-MDS + Temporal Static-Dwell Segmentation (exact 1:1 station detection without false merges/splits)
    n = len(samples)
    static_runs = []
    if n >= 8:
        d_adj = [dist_prec(svecs[i], svecs[i + 1], stable_aps) for i in range(n - 1)]
        is_quiet = [((d_adj[i - 1] if i > 0 else 0.0) <= 3.6 and (d_adj[i] if i < n - 1 else 0.0) <= 3.6) for i in range(n)]
        run = []
        for i, q in enumerate(is_quiet):
            if q:
                run.append(i)
            else:
                if len(run) >= 6:
                    static_runs.append(run)
                run = []
        if len(run) >= 6:
            static_runs.append(run)
    else:
        static_runs = [list(range(n))]

    if not static_runs:
        static_runs = [list(range(n))]

    # Merge adjacent static runs ONLY if separated by a short glitch (<= 5 samples) AND RF centroids are close (< thresh)
    thresh = float(config.get("thresh", 5.4))
    merged_runs = []
    for run in static_runs:
        if merged_runs:
            prev = merged_runs[-1]
            gap = run[0] - prev[-1] - 1
            if gap <= 18:
                # Compare median vectors of prev vs run
                kv_p = defaultdict(list)
                for idx in prev:
                    for k, v in svecs[idx].items():
                        kv_p[k].append(v)
                kv_r = defaultdict(list)
                for idx in run:
                    for k, v in svecs[idx].items():
                        kv_r[k].append(v)
                vp = {k: statistics.median(vs) for k, vs in kv_p.items()}
                vr = {k: statistics.median(vs) for k, vs in kv_r.items()}
                if dist_prec(vp, vr, stable_aps) <= thresh:
                    merged_runs[-1] = prev + run
                    continue
        merged_runs.append(run)

    static_idx = [i for run in merged_runs for i in run]
    static_set = set(static_idx)
    filtered_moving = n - len(static_idx)

    svecs_static = [svecs[i] for i in static_idx]
    coords_rf_st, _, _, _ = compute_mds_3d(svecs_static, stable_aps)
    ns = len(svecs_static)
    spot_ids_st = []
    for sid, run in enumerate(merged_runs, 1):
        spot_ids_st.extend([sid] * len(run))

    # Map ALL samples (including recent live ones) into the static RF-MDS space & spot IDs for live display
    st_lookup = {orig_i: k for k, orig_i in enumerate(static_idx)}
    coords_rf = []
    spot_ids = []
    for i in range(n):
        if i in st_lookup:
            k = st_lookup[i]
            coords_rf.append(coords_rf_st[k])
            spot_ids.append(spot_ids_st[k])
        else:
            dists_st = sorted((dist_prec(svecs[i], svecs_static[k], stable_aps), k) for k in range(ns))[:4]
            ws = [1.0 / max(0.3, d * d) for d, _ in dists_st]
            sw = sum(ws) or 1.0
            rx = sum(coords_rf_st[k][0] * w for (_, k), w in zip(dists_st, ws)) / sw
            ry = sum(coords_rf_st[k][1] * w for (_, k), w in zip(dists_st, ws)) / sw
            rz = sum(coords_rf_st[k][2] * w for (_, k), w in zip(dists_st, ws)) / sw
            coords_rf.append((round(rx, 4), round(ry, 4), round(rz, 4)))
            spot_ids.append(spot_ids_st[dists_st[0][1]])

    # Compute clean RF centroids strictly from STATIC points of each Spot 1..K
    spot_members = defaultdict(list)
    for k, orig_i in enumerate(static_idx):
        spot_members[spot_ids_st[k]].append(orig_i)

    rf_anchors = {}
    spot_rf_vecs = {}
    for sid, idxs in sorted(spot_members.items()):
        sname = f"Spot {sid}"
        rf_anchors[sname] = (
            statistics.mean(coords_rf[i][0] for i in idxs),
            statistics.mean(coords_rf[i][1] for i in idxs),
            statistics.mean(coords_rf[i][2] for i in idxs),
        )
        kv = defaultdict(list)
        kc = Counter()
        for i in idxs:
            for k, v in svecs[i].items():
                kc[k] += 1
                kv[k].append(v)
        spot_rf_vecs[sname] = {k: round(statistics.median(vs), 1) for k, vs in kv.items() if kc[k] >= max(1, len(idxs) * 0.35)}

    # 2. Exact Hybrid 3D Metric Calibration (Direct Full-RF Anchor Solver + Affine + Full-RF RBF Warp)
    coords_m, anchor_m, cal_edges, calibrated_m, calibrated_h, s0 = align_rf_to_real_meters_3d(
        coords_rf, rf_anchors, spot_heights, meter_links,
        spot_vecs=spot_rf_vecs, query_vecs=svecs, stable_aps=stable_aps,
    )

    # Build clean spot summaries in REAL METERS + RF anchor vectors
    spot_summaries = []
    spot_anchors = {}
    for sid, idxs in sorted(spot_members.items()):
        sname = f"Spot {sid}"
        am = anchor_m.get(sname, (0.0, 0.0, 0.0))
        kv = defaultdict(list)
        kc = Counter()
        for i in idxs:
            for k, v in svecs[i].items():
                kc[k] += 1
                kv[k].append(v)
        spot_anchors[sid] = {k: round(statistics.median(vs), 1) for k, vs in kv.items() if kc[k] >= max(1, len(idxs) * 0.35)}
        # Scatter of samples around solved meter anchor
        sc_errs = [math.sqrt(sum((coords_m[i][d] - am[d]) ** 2 for d in range(3))) for i in idxs]
        spot_summaries.append({
            "id": sid,
            "name": sname,
            "count": len(idxs),
            "cx": am[0], "cy": am[1], "cz": am[2],
            "h_true": spot_heights.get(sname),
            "scatter_m": round(statistics.median(sc_errs), 2) if sc_errs else 0.0,
            "first": samples[idxs[0]]["t"],
            "last": samples[idxs[-1]]["t"],
        })

    # 3. Real Meter Horizontal Planes & 3D AP Positions strictly from STATIC points
    coords_m_st = [coords_m[i] for i in static_idx]
    planes, _, plane_meta = build_metric_planes(coords_m_st, spot_summaries, spot_heights, mode=config.get("planes_mode", "auto"))
    real_planes = [p for p in planes if not p["is_floor"]]
    plane_ids = [min(real_planes, key=lambda p: abs(coords_m[i][2] - p["z"]))["id"] for i in range(n)]
    ap_positions = estimate_ap_positions_3d_meters(coords_m_st, svecs_static, ap_counts, ap_name)

    cur_c = coords_m[-1]
    prev_c = coords_m[-2] if n >= 2 else cur_c
    step_m = round(math.sqrt(sum((cur_c[d] - prev_c[d]) ** 2 for d in range(3))), 2)

    for ap in ap_positions:
        ap["map_m"] = round(math.sqrt((ap["x"] - cur_c[0]) ** 2 + (ap["y"] - cur_c[1]) ** 2 + (ap["z"] - cur_c[2]) ** 2), 1)

    # Learned spots
    learned_raw = []
    latest_ranking = []
    latest_conf = 0.0
    if learned_spots:
        for i, sv in enumerate(svecs):
            lbl, ld, rnk, conf = classify_learned(sv, stable_aps)
            learned_raw.append((lbl, ld))
            if i == n - 1:
                latest_ranking = rnk
                latest_conf = conf
        learned_hyst = apply_hysteresis([x[0] for x in learned_raw], hyst=2)
    else:
        learned_hyst = [None] * n

    # Motion & Heading
    d_prev = round(dist_prec(svecs[-1], svecs[-2], stable_aps), 2) if n >= 2 else 0.0
    cur_sid = spot_ids[-1]
    if d_prev < 1.3:
        motion_state = "Ruhig"
    elif d_prev < 2.8:
        motion_state = "Drehung / leicht bewegt"
    else:
        motion_state = "Positionswechsel"

    heading = estimate_horizontal_heading(cur_c, samples[-1]["vec"], spot_anchors[cur_sid], ap_positions)

    # Spot ranking + live meter lines from current Kindle to all Spots
    auto_ranking = []
    spot_overlay_lines = []
    for sp in spot_summaries:
        sid = sp["id"]
        d_rf = dist_prec(svecs[-1], spot_anchors[sid], stable_aps)
        d_m = round(math.sqrt((sp["cx"] - cur_c[0]) ** 2 + (sp["cy"] - cur_c[1]) ** 2 + (sp["cz"] - cur_c[2]) ** 2), 2)
        auto_ranking.append({"name": sp["name"], "dist": round(d_rf, 2), "protos": sp["count"], "meters": d_m, "h": sp["cz"]})
        spot_overlay_lines.append({"name": sp["name"], "x": sp["cx"], "y": sp["cy"], "z": sp["cz"], "meters": d_m})
    auto_ranking.sort(key=lambda x: x["dist"])
    exps_a = [math.exp(-x["dist"] / 1.5) for x in auto_ranking]
    sum_a = sum(exps_a) or 1.0
    for i, x in enumerate(auto_ranking):
        x["prob"] = round(100.0 * exps_a[i] / sum_a, 1)

    top8 = [k for k, _ in ap_counts.most_common(10) if k in stable_aps][:8]
    top8_idx = {k: i for i, k in enumerate(top8)}

    pts = []
    for i in static_idx:
        s = samples[i]
        vals = {str(top8_idx[k]): s["vec"][k] for k in s["vec"] if k in top8_idx}
        hits = {str(top8_idx[k]): s["hits"].get(k, 1) for k in s["vec"] if k in top8_idx}
        pts.append({
            "seq": s["seq"], "t": s["t"], "mode": s["mode"],
            "x": coords_m[i][0], "y": coords_m[i][1], "z": coords_m[i][2],
            "spot": spot_ids[i],
            "plane": plane_ids[i],
            "learned": learned_hyst[i],
            "nAP": len(s["vec"]),
            "stale": s["stale"],
            "s1": s["s1_fresh"],
            "dur": s["dur"],
            "pct": s["pct"],
            "v": vals,
            "h": hits,
        })
    # Also include the very latest live point if it's currently moving/unsettled so the live cursor stays responsive
    if (n - 1) not in static_set:
        s = samples[-1]
        vals = {str(top8_idx[k]): s["vec"][k] for k in s["vec"] if k in top8_idx}
        hits = {str(top8_idx[k]): s["hits"].get(k, 1) for k in s["vec"] if k in top8_idx}
        pts.append({
            "seq": s["seq"], "t": s["t"], "mode": s["mode"],
            "x": coords_m[-1][0], "y": coords_m[-1][1], "z": coords_m[-1][2],
            "spot": spot_ids[-1],
            "plane": plane_ids[-1],
            "learned": learned_hyst[-1],
            "nAP": len(s["vec"]),
            "stale": s["stale"],
            "s1": s["s1_fresh"],
            "dur": s["dur"],
            "pct": s["pct"],
            "v": vals,
            "h": hits,
            "live_moving": True,
        })

    return {
        "status": "live",
        "active_mode": ACTIVE_MODE,
        "dropped_legacy": dropped,
        "filtered_moving": filtered_moving,
        "static_count": len(static_idx),
        "updated": time.strftime("%H:%M:%S"),
        "count": len(pts),
        "first_seq": samples[0]["seq"],
        "thresh": thresh,
        "planes_mode": config.get("planes_mode", "auto"),
        "stable_ap_count": len(stable_aps),
        "total_ap_count": len(ap_counts),
        "motion": motion_state,
        "d_prev": d_prev,
        "step_m": step_m,
        "cur_h_m": round(cur_c[2], 2),
        "calibrated_m": calibrated_m,
        "calibrated_h": calibrated_h,
        "s0_m_per_rf": s0,
        "spot_heights": spot_heights,
        "meter_links": meter_links,
        "cal_edges": cal_edges,
        "spot_lines": spot_overlay_lines,
        "heading": heading,
        "planes": planes,
        "plane_meta": plane_meta,
        "ap_positions": ap_positions,
        "learned_names": {k: len(v.get("protos", [])) for k, v in learned_spots.items()},
        "learned_active": bool(learned_spots),
        "learned_conf": latest_conf if learned_spots else (auto_ranking[0]["prob"] if auto_ranking else 0.0),
        "ranking": latest_ranking if learned_spots else auto_ranking[:6],
        "record_job": {
            "active": record_job["active"],
            "name": record_job["name"],
            "rem_s": max(0, int(record_job["end_ts"] - time.time())) if record_job["active"] else 0,
            "added": record_job["added"],
        },
        "aps": [{"id": i, "name": ap_name(k), "freq": int(k.split(":")[0])} for i, k in enumerate(top8)],
        "spots": spot_summaries,
        "points": pts,
    }


def recompute_now():
    global latest_payload
    with state_lock:
        rows = list(raw_rows_cache)
    if rows:
        payload = analyze_rows(rows)
        with state_lock:
            latest_payload = payload


def poller_loop():
    global latest_payload, raw_rows_cache
    while True:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            if KINDLE_HOST:
                tmp_cache = LOCAL_CACHE + ".tmp"
                subprocess.run(
                    ["scp", "-q", "-o", "ConnectTimeout=4", f"{KINDLE_HOST}:{REMOTE_FILE}", tmp_cache],
                    timeout=8, check=False,
                )
                if os.path.exists(tmp_cache) and os.path.getsize(tmp_cache) > 0:
                    os.replace(tmp_cache, LOCAL_CACHE)
            if os.path.exists(LOCAL_CACHE) and os.path.getsize(LOCAL_CACHE) > 0:
                with open(LOCAL_CACHE, "r", encoding="utf-8", errors="ignore") as f:
                    rows = []
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rows.append(json.loads(line))
                        except Exception:
                            pass
                if rows:
                    with state_lock:
                        raw_rows_cache = rows
                    payload = analyze_rows(rows)
                    with state_lock:
                        latest_payload = payload
        except Exception as exc:
            with state_lock:
                latest_payload["error"] = str(exc)
        time.sleep(4)


HTML_PAGE = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<title>Kindle Wi-Fi 3D Meter-Karte (burst5_tsf)</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:14px; }
  .wrap { max-width:1260px; margin:auto; }
  .hdr { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; margin-bottom:12px; }
  .title { font-size:17px; font-weight:700; }
  .meta { color:#94a3b8; font-size:12px; font-family:monospace; }
  .badges { display:flex; gap:7px; align-items:center; flex-wrap:wrap; }
  .badge { background:#0284c7; color:#fff; padding:4px 11px; border-radius:999px; font-size:12.5px; font-weight:600; }
  .badge.sec { background:#1e293b; border:1px solid #334155; color:#cbd5e1; font-weight:500; }
  .badge.ok { background:#059669; }
  .badge.warn { background:#d97706; }
  .grid { display:grid; grid-template-columns: 1.55fr 1fr; gap:14px; }
  @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
  .card { background:#111c33; border:1px solid #24324d; border-radius:10px; padding:13px; }
  .card h3 { margin:0 0 9px; font-size:12.5px; text-transform:uppercase; letter-spacing:0.05em; color:#94a3b8; display:flex; justify-content:space-between; align-items:center; gap:8px; }
  canvas { width:100%; height:470px; background:#060c18; border-radius:8px; display:block; cursor:grab; touch-action:none; }
  canvas:active { cursor:grabbing; }
  .bar-row { display:flex; align-items:center; gap:8px; margin:5px 0; font-size:12px; }
  .bar-lbl { width:130px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:#cbd5e1; }
  .bar-track { flex:1; height:10px; background:#070d19; border-radius:6px; overflow:hidden; }
  .bar-fill { height:100%; background:#38bdf8; transition:width 0.25s; }
  .bar-val { width:78px; text-align:right; font-family:monospace; font-size:11.5px; color:#e2e8f0; }
  .ctrl-row { display:flex; gap:6px; flex-wrap:wrap; align-items:center; margin-top:8px; font-size:12px; }
  button { background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:6px; padding:4px 9px; font-size:12px; cursor:pointer; }
  button:hover { background:#273549; }
  button.pri { background:#0284c7; border-color:#0284c7; color:#fff; font-weight:600; }
  button.active { background:#0ea5e9; border-color:#38bdf8; color:#0b1120; font-weight:700; }
  input[type=text] { background:#070d19; border:1px solid #334155; color:#e2e8f0; border-radius:6px; padding:5px 8px; font-size:12px; flex:1; min-width:75px; }
  input[type=range] { accent-color:#38bdf8; }
  .rank-row { display:flex; justify-content:space-between; font-size:12px; padding:4px 6px; border-radius:5px; margin:3px 0; background:#0b1326; }
  .spot-tbl { width:100%; border-collapse:collapse; font-size:11.5px; }
  .spot-tbl th { text-align:right; color:#94a3b8; font-weight:600; font-size:10.5px; text-transform:uppercase; padding:3px 5px 5px; border-bottom:1px solid #1e293b; cursor:help; }
  .spot-tbl th:first-child, .spot-tbl td:first-child { text-align:left; }
  .spot-tbl td { text-align:right; padding:4px 5px; border-bottom:1px solid #0f1a30; font-family:monospace; }
  .spot-tbl td:first-child { font-family:inherit; }
  .spot-tbl tbody tr { cursor:pointer; }
  .spot-tbl tbody tr:hover { background:#16223d; }
  .sub { font-size:11.5px; color:#94a3b8; margin-top:6px; line-height:1.4; }
</style>
</head>
<body>
<div class="wrap">
  <div class="hdr">
    <div>
      <div class="title">Kindle PW2 — Kalibrierte 3D-Meter-Karte (<code>burst5_tsf</code>)</div>
      <div id="meta" class="meta">verbinde...</div>
    </div>
    <div class="badges">
      <span id="heightBadge" class="badge sec">h = — m</span>
      <span id="headingBadge" class="badge sec">Ausrichtung: —</span>
      <span id="motionBadge" class="badge sec">—</span>
      <span id="spotBadge" class="badge">Spot ?</span>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h3>
        <span>Drehbare 3D-Raumkarte in Metern (Boden 0,00 m + Höhen-Ebenen + APs)</span>
        <span id="planeBadge" style="font-family:monospace;font-weight:500;color:#38bdf8;"></span>
      </h3>
      <canvas id="map" width="740" height="470"></canvas>

      <div class="ctrl-row" style="justify-content:space-between;">
        <div class="ctrl-row" style="margin:0;">
          <button onclick="setView(89, yawDeg)">Draufsicht (2D)</button>
          <button onclick="setView(30, yawDeg)">3D-Ansicht</button>
          <button onclick="setView(7, yawDeg)">Seitenansicht (Höhen)</button>
          <button id="mirrorBtn" onclick="toggleMirror()">Spiegeln</button>
          <button id="apToggleBtn" class="active" onclick="toggleAPs()">APs</button>
          <button id="planeToggleBtn" class="active" onclick="togglePlanes()">Ebenen</button>
        </div>
        <div class="ctrl-row" style="margin:0;">
          <span style="color:#94a3b8;">Drehen:</span>
          <input id="yawSlider" type="range" min="0" max="360" value="32" style="width:96px;" />
          <span id="yawLbl" style="font-family:monospace;width:34px;">32°</span>
          <span style="color:#94a3b8;">Kippen:</span>
          <input id="pitchSlider" type="range" min="5" max="89" value="30" style="width:76px;" />
          <span id="pitchLbl" style="font-family:monospace;width:30px;">30°</span>
        </div>
      </div>

      <div class="ctrl-row" style="justify-content:space-between;border-top:1px solid #1e293b;padding-top:8px;">
        <div class="ctrl-row" style="margin:0;">
          <span style="color:#94a3b8;">Spot-Auflösung:</span>
          <button onclick="setConfig({thresh:5.2})" id="th520">Fein (5.2)</button>
          <button onclick="setConfig({thresh:5.8})" id="th580">Präzise (5.8)</button>
          <button onclick="setConfig({thresh:6.4})" id="th640">Robust (6.4)</button>
        </div>
        <div class="ctrl-row" style="margin:0;">
          <span style="color:#94a3b8;">Ebenen:</span>
          <button onclick="setConfig({planes:'auto'})" id="plauto">Auto (echte h)</button>
          <button onclick="setConfig({planes:'1'})" id="pl1">1</button>
          <button onclick="setConfig({planes:'2'})" id="pl2">2</button>
          <button onclick="setConfig({planes:'3'})" id="pl3">3</button>
        </div>
      </div>
      <div class="sub">Grüne Linien = eingemessene Referenz-Distanzen · Gestrichelte blaue Linien = Live-Abstand zum aktuellen Kindle · Rauten (◆) = geschätzte AP-Positionen in Metern · Maus ziehen = 3D drehen/kippen, Rad = Zoom.</div>
    </div>

    <div style="display:flex;flex-direction:column;gap:12px;">
      <div class="card">
        <h3><span>Live AP-Pegel (<code>burst5_tsf</code>, frisch)</span><span id="scanMeta" style="font-family:monospace;font-weight:400;"></span></h3>
        <div id="bars"></div>
      </div>

      <div class="card">
        <h3><span>Eingemessene Punkte (3D-Meter &amp; Streuung)</span><span id="calBadge" style="font-family:monospace;color:#34d399;"></span></h3>
        <div id="spotTable"></div>
      </div>

      <div class="card">
        <h3><span>Geschätzte 3D-AP-Positionen (Meter)</span><span id="apFilterInfo" style="font-family:monospace;font-weight:400;"></span></h3>
        <div id="apTable"></div>
      </div>

      <div class="card">
        <h3><span>Messpunkt erfassen &amp; kalibrieren</span><span id="recState" style="color:#38bdf8;font-family:monospace;"></span></h3>
        <div class="ctrl-row" style="margin-top:0;">
          <select id="calSpot" style="background:#070d19;border:1px solid #334155;color:#e2e8f0;border-radius:6px;padding:5px 8px;font-size:12px;flex:1;min-width:105px;"></select>
          <input id="hVal" type="text" placeholder="Höhe h (m)" style="max-width:86px;" />
          <button onclick="quickFloor()" title="Höhe 0,00 m (Boden) setzen">0 m</button>
          <button class="pri" onclick="setHeight()">Höhe</button>
        </div>
        <div class="ctrl-row">
          <select id="linkA" style="background:#070d19;border:1px solid #334155;color:#e2e8f0;border-radius:6px;padding:5px 8px;font-size:12px;flex:1;min-width:85px;"></select>
          <span style="color:#64748b;">↔</span>
          <select id="linkB" style="background:#070d19;border:1px solid #334155;color:#e2e8f0;border-radius:6px;padding:5px 8px;font-size:12px;flex:1;min-width:85px;"></select>
          <input id="linkM" type="text" placeholder="Meter" style="max-width:68px;" />
          <button onclick="addMeterLink()">Distanz</button>
        </div>
        <div class="ctrl-row" style="justify-content:space-between;border-top:1px solid #1e293b;padding-top:8px;">
          <button class="pri" onclick="saveMeasurementPoint()">Messpunkt erfassen (h + m)</button>
          <button id="recBtn" onclick="toggleRecord360()">360°-Scan (45 s)</button>
        </div>
        <div id="linksList" class="sub"></div>
      </div>
    </div>
  </div>
</div>

<script>
const PAL = ['#38bdf8','#34d399','#f472b6','#fbbf24','#a78bfa','#fb7185','#2dd4bf','#f97316'];
const PLANE_COL = ['rgba(56,189,248,', 'rgba(52,211,153,', 'rgba(251,191,36,', 'rgba(244,114,182,'];

let lastData = null;
let yawDeg = 32;
let pitchDeg = 30;
let zoom = 1.0;
let mirrorX = false;
let showAPs = true;
let showPlanes = true;
let dragging = false, lastMX = 0, lastMY = 0;

const canvas = document.getElementById('map');
const ctx = canvas.getContext('2d');

function setView(p, y) {
  pitchDeg = Math.max(5, Math.min(89, p));
  yawDeg = ((y % 360) + 360) % 360;
  document.getElementById('yawSlider').value = Math.round(yawDeg);
  document.getElementById('pitchSlider').value = Math.round(pitchDeg);
  document.getElementById('yawLbl').textContent = Math.round(yawDeg) + '°';
  document.getElementById('pitchLbl').textContent = Math.round(pitchDeg) + '°';
  renderMap();
}
function toggleMirror() { mirrorX = !mirrorX; document.getElementById('mirrorBtn').className = mirrorX ? 'active' : ''; renderMap(); }
function toggleAPs() { showAPs = !showAPs; document.getElementById('apToggleBtn').className = showAPs ? 'active' : ''; renderMap(); }
function togglePlanes() { showPlanes = !showPlanes; document.getElementById('planeToggleBtn').className = showPlanes ? 'active' : ''; renderMap(); }

document.getElementById('yawSlider').addEventListener('input', e => setView(pitchDeg, Number(e.target.value)));
document.getElementById('pitchSlider').addEventListener('input', e => setView(Number(e.target.value), yawDeg));
canvas.addEventListener('mousedown', e => { dragging = true; lastMX = e.clientX; lastMY = e.clientY; });
window.addEventListener('mouseup', () => dragging = false);
window.addEventListener('mousemove', e => {
  if (!dragging) return;
  const dx = e.clientX - lastMX, dy = e.clientY - lastMY;
  lastMX = e.clientX; lastMY = e.clientY;
  setView(pitchDeg + dy * 0.45, yawDeg + dx * 0.55);
});
canvas.addEventListener('wheel', e => {
  e.preventDefault();
  zoom = Math.max(0.45, Math.min(3.5, zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
  renderMap();
}, { passive: false });

function showRecMsg(msg, isErr) {
  const el = document.getElementById('recState');
  el.textContent = msg;
  el.style.color = isErr ? '#fb7185' : '#34d399';
  clearTimeout(window._recMsgT);
  window._recMsgT = setTimeout(() => { if (!lastData?.record_job?.active) el.textContent = ''; }, 4000);
}
function selectSpotForCal(name) {
  const cs = document.getElementById('calSpot');
  if (cs && [...cs.options].some(o => o.value === name)) cs.value = name;
  const lb = document.getElementById('linkB');
  if (lb && [...lb.options].some(o => o.value === name)) lb.value = name;
  const sp = (lastData?.spots || []).find(s => s.name === name);
  if (sp && sp.h_true != null) document.getElementById('hVal').value = String(sp.h_true);
}
function quickFloor() {
  document.getElementById('hVal').value = '0';
  setHeight();
}
async function setConfig(obj) {
  const qs = Object.entries(obj).map(([k,v]) => `${k}=${encodeURIComponent(v)}`).join('&');
  await fetch('/api/config?' + qs, { method: 'POST' });
  refresh();
}
async function setHeight() {
  const s = document.getElementById('calSpot').value.trim();
  const h = parseFloat(document.getElementById('hVal').value.replace(',', '.'));
  if (!s || isNaN(h)) { showRecMsg('Spot & Höhe angeben', true); return; }
  await fetch('/api/set_height?spot=' + encodeURIComponent(s) + '&h=' + h, { method: 'POST' });
  showRecMsg(`${s}: h=${h.toFixed(2)}m gespeichert`);
  refresh();
}
async function addMeterLink() {
  const a = document.getElementById('linkA').value.trim();
  const b = document.getElementById('linkB').value.trim();
  const m = parseFloat(document.getElementById('linkM').value.replace(',', '.'));
  if (!a || !b || a === b || !m || m <= 0) { showRecMsg('2 verschiedene Spots & Meter > 0', true); return; }
  await fetch('/api/link_meters?a=' + encodeURIComponent(a) + '&b=' + encodeURIComponent(b) + '&m=' + m, { method: 'POST' });
  showRecMsg(`${a}↔${b}: ${m.toFixed(2)}m gespeichert`);
  refresh();
}
async function saveMeasurementPoint() {
  const s = document.getElementById('calSpot').value.trim();
  const hRaw = document.getElementById('hVal').value.trim().replace(',', '.');
  const a = document.getElementById('linkA').value.trim();
  const b = document.getElementById('linkB').value.trim();
  const mRaw = document.getElementById('linkM').value.trim().replace(',', '.');
  const h = hRaw === '' ? NaN : parseFloat(hRaw);
  const m = mRaw === '' ? NaN : parseFloat(mRaw);
  if (!s || (isNaN(h) && (isNaN(m) || m <= 0))) { showRecMsg('Mind. Höhe h oder Distanz m angeben', true); return; }
  const params = new URLSearchParams({ spot: s });
  if (!isNaN(h)) params.set('h', String(h));
  if (a && b && a !== b && !isNaN(m) && m > 0) {
    params.set('a', a); params.set('b', b); params.set('m', String(m));
  }
  await fetch('/api/save_spot?' + params.toString(), { method: 'POST' });
  document.getElementById('linkM').value = '';
  showRecMsg(`${s} erfasst` + (!isNaN(h) ? ` (h=${h.toFixed(2)}m)` : '') + (!isNaN(m) && m > 0 ? ` · ${m.toFixed(2)}m` : ''));
  refresh();
}
async function delMeterLink(a, b) {
  await fetch('/api/delete_link?a=' + encodeURIComponent(a) + '&b=' + encodeURIComponent(b), { method: 'POST' });
  showRecMsg(`${a}↔${b} entfernt`);
  refresh();
}
async function toggleRecord360() {
  const active = Boolean(lastData?.record_job?.active);
  const s = document.getElementById('calSpot').value.trim() || 'Spot';
  const url = active ? '/api/record?action=stop' : ('/api/record?action=start&dur=45&name=' + encodeURIComponent(s));
  await fetch(url, { method: 'POST' });
  refresh();
}

function renderMap() {
  if (!lastData || !lastData.points || !lastData.points.length) return;
  const d = lastData;
  const pts = d.points;
  const cur = pts[pts.length - 1];
  const aps = showAPs ? (d.ap_positions || []) : [];
  const spots = d.spots || [];

  ctx.clearRect(0, 0, canvas.width, canvas.height);

  // Center scene around spot bounding box center (keeping z=0 floor visible)
  const allX = pts.map(p => p.x).concat(aps.map(a => a.x));
  const allY = pts.map(p => p.y).concat(aps.map(a => a.y));
  const allZ = pts.map(p => p.z).concat([0.0]);
  const midX = (Math.min(...allX) + Math.max(...allX)) / 2;
  const midY = (Math.min(...allY) + Math.max(...allY)) / 2;
  const midZ = (Math.min(...allZ) + Math.max(...allZ)) / 2;

  let maxR = 2.5;
  pts.forEach(p => { maxR = Math.max(maxR, Math.hypot(p.x - midX, p.y - midY, p.z - midZ)); });
  aps.forEach(a => { maxR = Math.max(maxR, Math.hypot(a.x - midX, a.y - midY, a.z - midZ)); });
  const scale = (Math.min(canvas.width, canvas.height) * 0.37) / maxR;

  function proj(x, y, z) {
    const lx = mirrorX ? -(x - midX) : (x - midX);
    const ly = y - midY;
    const lz = z - midZ;
    const yaw = yawDeg * Math.PI / 180;
    const pitch = pitchDeg * Math.PI / 180;
    const rx = lx * Math.cos(yaw) - ly * Math.sin(yaw);
    const ry = lx * Math.sin(yaw) + ly * Math.cos(yaw);
    const sx = rx;
    const sy = ry * Math.sin(pitch) + lz * Math.cos(pitch);
    const depth = -ry * Math.cos(pitch) + lz * Math.sin(pitch);
    const persp = 1.0 / (1.0 - depth * 0.035);
    return {
      px: canvas.width / 2 + sx * scale * zoom * persp,
      py: canvas.height / 2 - sy * scale * zoom * persp,
      depth,
    };
  }

  // Horizontal grid bounds in meters (rounded to clean integer meters!)
  const spanM = Math.ceil(maxR * 0.95);
  const xMin = Math.floor(midX - spanM), xMax = Math.ceil(midX + spanM);
  const yMin = Math.floor(midY - spanM), yMax = Math.ceil(midY + spanM);

  // 1. Draw Boden (0.00 m) + Horizontal Height Planes
  const planes = d.planes || [];
  if (showPlanes) {
    planes.forEach((pl, pi) => {
      const isFloor = !!pl.is_floor;
      const baseCol = isFloor ? 'rgba(148,163,184,' : PLANE_COL[(pl.id - 1) % PLANE_COL.length];
      const corners = [
        proj(xMin, yMin, pl.z), proj(xMax, yMin, pl.z),
        proj(xMax, yMax, pl.z), proj(xMin, yMax, pl.z),
      ];
      ctx.fillStyle = baseCol + (isFloor ? '0.06)' : '0.06)');
      ctx.strokeStyle = baseCol + (isFloor ? '0.35)' : '0.38)');
      ctx.lineWidth = isFloor ? 1.4 : 1.0;
      ctx.beginPath();
      corners.forEach((c, i) => i ? ctx.lineTo(c.px, c.py) : ctx.moveTo(c.px, c.py));
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // 1-meter grid on Boden (0.00m)
      if (isFloor) {
        ctx.strokeStyle = 'rgba(148,163,184,0.14)';
        ctx.lineWidth = 0.8;
        for (let gx = xMin + 1; gx < xMax; gx++) {
          const a = proj(gx, yMin, 0), b = proj(gx, yMax, 0);
          ctx.beginPath(); ctx.moveTo(a.px, a.py); ctx.lineTo(b.px, b.py); ctx.stroke();
        }
        for (let gy = yMin + 1; gy < yMax; gy++) {
          const a = proj(xMin, gy, 0), b = proj(xMax, gy, 0);
          ctx.beginPath(); ctx.moveTo(a.px, a.py); ctx.lineTo(b.px, b.py); ctx.stroke();
        }
      }
      ctx.fillStyle = baseCol + (isFloor ? '0.85)' : '0.95)');
      ctx.font = '600 11px system-ui';
      ctx.fillText(pl.label, corners[0].px + 6, corners[0].py - 5);
    });
  }

  // 2. Compass labels on Boden (0.00m)
  ctx.font = '600 10.5px monospace';
  ctx.fillStyle = 'rgba(148,163,184,0.75)';
  [
    { lbl: '0° (+X)', x: xMax + 0.5, y: midY },
    { lbl: '90° (+Y)', x: midX, y: yMax + 0.5 },
    { lbl: '180° (-X)', x: xMin - 0.5, y: midY },
    { lbl: '270° (-Y)', x: midX, y: yMin - 0.5 },
  ].forEach(cd => {
    const p = proj(cd.x, cd.y, 0);
    ctx.fillText(cd.lbl, p.px - 22, p.py + 4);
  });

  // 3. Exact measured calibration edges (green) between Anchors
  (d.cal_edges || []).forEach(ed => {
    const p1 = proj(ed.ax, ed.ay, ed.az);
    const p2 = proj(ed.bx, ed.by, ed.bz);
    ctx.strokeStyle = 'rgba(52,211,153,0.75)';
    ctx.lineWidth = 2.0;
    ctx.beginPath(); ctx.moveTo(p1.px, p1.py); ctx.lineTo(p2.px, p2.py); ctx.stroke();
    const mx = (p1.px + p2.px) / 2, my = (p1.py + p2.py) / 2;
    ctx.fillStyle = '#6ee7b7';
    ctx.font = '700 11px monospace';
    ctx.fillText(`${ed.true_m.toFixed(2)} m`, mx + 4, my - 5);
  });

  // 4. Trajectory path
  ctx.strokeStyle = 'rgba(148,163,184,0.25)';
  ctx.lineWidth = 1.2;
  ctx.beginPath();
  pts.forEach((p, i) => {
    const pr = proj(p.x, p.y, p.z);
    if (i === 0) ctx.moveTo(pr.px, pr.py); else ctx.lineTo(pr.px, pr.py);
  });
  ctx.stroke();

  // 5. Depth-sorted points + anchor stems + APs
  const items = [];
  pts.forEach((p, i) => items.push({ kind: 'pt', p, i, pr: proj(p.x, p.y, p.z), fl: proj(p.x, p.y, 0) }));
  spots.forEach(sp => items.push({ kind: 'sp', sp, pr: proj(sp.cx, sp.cy, sp.cz), fl: proj(sp.cx, sp.cy, 0) }));
  aps.forEach(a => items.push({ kind: 'ap', a, pr: proj(a.x, a.y, a.z), fl: proj(a.x, a.y, 0) }));
  items.sort((a, b) => a.pr.depth - b.pr.depth);

  items.forEach(it => {
    if (it.kind === 'pt') {
      const { p, i, pr, fl } = it;
      const col = PAL[(p.spot - 1) % PAL.length];
      const isLast = i === pts.length - 1;
      if (isLast) {
        ctx.strokeStyle = '#ffffff';
        ctx.globalAlpha = 0.65;
        ctx.setLineDash([3, 3]);
        ctx.lineWidth = 1.4;
        ctx.beginPath(); ctx.moveTo(fl.px, fl.py); ctx.lineTo(pr.px, pr.py); ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.fillStyle = col;
      ctx.globalAlpha = isLast ? 1 : (i >= pts.length - 10 ? 0.72 : 0.34);
      ctx.beginPath();
      ctx.arc(pr.px, pr.py, isLast ? 7 : 3.2, 0, Math.PI * 2);
      ctx.fill();
      if (isLast) {
        ctx.globalAlpha = 1;
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 2.2;
        ctx.beginPath(); ctx.arc(pr.px, pr.py, 10.5, 0, Math.PI * 2); ctx.stroke();
      }
    } else if (it.kind === 'sp') {
      const { sp, pr, fl } = it;
      const col = PAL[(sp.id - 1) % PAL.length];
      ctx.globalAlpha = 0.75;
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.moveTo(fl.px, fl.py); ctx.lineTo(pr.px, pr.py); ctx.stroke();
      ctx.fillStyle = col;
      ctx.beginPath(); ctx.arc(fl.px, fl.py, 3, 0, Math.PI * 2); ctx.fill();
      ctx.globalAlpha = 1;
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.arc(pr.px, pr.py, 6, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      ctx.font = '700 11.5px system-ui';
      ctx.fillText(`${sp.name} (h=${sp.cz.toFixed(2)}m)`, pr.px + 9, pr.py - 6);
    } else {
      const { a, pr, fl } = it;
      ctx.globalAlpha = 0.4;
      ctx.strokeStyle = '#f59e0b';
      ctx.setLineDash([2, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(fl.px, fl.py); ctx.lineTo(pr.px, pr.py); ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 0.95;
      ctx.fillStyle = '#f59e0b';
      ctx.strokeStyle = '#fef3c7';
      ctx.lineWidth = 1.3;
      const r = 6;
      ctx.beginPath();
      ctx.moveTo(pr.px, pr.py - r); ctx.lineTo(pr.px + r, pr.py);
      ctx.lineTo(pr.px, pr.py + r); ctx.lineTo(pr.px - r, pr.py);
      ctx.closePath(); ctx.fill(); ctx.stroke();
      ctx.fillStyle = '#fde68a';
      ctx.font = '600 11px system-ui';
      ctx.fillText(`${a.name} (${a.map_m}m)`, pr.px + 8, pr.py + 4);
    }
  });
  ctx.globalAlpha = 1;

  // 6. Live dashed meter lines from current Kindle to other Spots
  (d.spot_lines || []).forEach(sl => {
    if (sl.meters < 0.6) return;
    const p0 = proj(cur.x, cur.y, cur.z);
    const p1 = proj(sl.x, sl.y, sl.z);
    ctx.strokeStyle = 'rgba(56,189,248,0.38)';
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1.1;
    ctx.beginPath(); ctx.moveTo(p0.px, p0.py); ctx.lineTo(p1.px, p1.py); ctx.stroke();
    ctx.setLineDash([]);
  });

  // 7. Horizontal orientation arrow at current Kindle
  const h = d.heading;
  if (h && h.valid) {
    const p0 = proj(cur.x, cur.y, cur.z);
    const p1 = proj(cur.x + h.dx * 1.1, cur.y + h.dy * 1.1, cur.z);
    ctx.strokeStyle = '#22d3ee';
    ctx.lineWidth = 3;
    ctx.beginPath(); ctx.moveTo(p0.px, p0.py); ctx.lineTo(p1.px, p1.py); ctx.stroke();
    const ang = Math.atan2(p1.py - p0.py, p1.px - p0.px);
    ctx.fillStyle = '#22d3ee';
    ctx.beginPath();
    ctx.moveTo(p1.px, p1.py);
    ctx.lineTo(p1.px - 9 * Math.cos(ang - 0.45), p1.py - 9 * Math.sin(ang - 0.45));
    ctx.lineTo(p1.px - 9 * Math.cos(ang + 0.45), p1.py - 9 * Math.sin(ang + 0.45));
    ctx.closePath(); ctx.fill();
  }

  // 8. Exact 1 m / 2 m Scale bar bottom-left
  const barMeters = maxR > 5 ? 2 : 1;
  const barPx = Math.max(26, Math.min(180, barMeters * scale * zoom));
  ctx.strokeStyle = '#e2e8f0';
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(18, canvas.height - 20); ctx.lineTo(18 + barPx, canvas.height - 20);
  ctx.moveTo(18, canvas.height - 25); ctx.lineTo(18, canvas.height - 15);
  ctx.moveTo(18 + barPx, canvas.height - 25); ctx.lineTo(18 + barPx, canvas.height - 15);
  ctx.stroke();
  ctx.fillStyle = '#e2e8f0';
  ctx.font = '600 11px monospace';
  ctx.fillText(`${barMeters},0 m (${d.calibrated_m ? '3D kalibriert' : 'geschätzt'})`, 18, canvas.height - 30);
}

async function refresh() {
  try {
    const r = await fetch('/api/data');
    const d = await r.json();
    if (!d.points || !d.points.length) return;
    lastData = d;
    const pts = d.points;
    const cur = pts[pts.length - 1];

    document.getElementById('meta').textContent =
      `burst5_tsf #${d.first_seq}–#${cur.seq} (${d.static_count} statisch, ${d.filtered_moving ?? 0} Bewegung ausgeblendet) · ${cur.t} (${cur.dur}s) · ${cur.nAP} APs · Akku ${cur.pct ?? '?'}% · Update ${d.updated}`;

    const sb = document.getElementById('spotBadge');
    sb.textContent = `Spot ${cur.spot} · ${d.learned_conf}%`;
    sb.className = 'badge ' + (d.learned_conf >= 70 ? 'ok' : d.learned_conf >= 45 ? '' : 'warn');

    document.getElementById('heightBadge').textContent = `h = ${d.cur_h_m.toFixed(2)} m`;
    document.getElementById('motionBadge').textContent = `${d.motion} (Δ=${d.step_m.toFixed(2)} m)`;
    document.getElementById('headingBadge').textContent = `Ausrichtung: ${(d.heading || {}).label || '—'}`;
    document.getElementById('planeBadge').textContent = (d.plane_meta || {}).quality || '';
    document.getElementById('apFilterInfo').textContent = `Stabile APs: ${d.stable_ap_count}/${d.total_ap_count}`;
    document.getElementById('scanMeta').textContent = cur.s1 != null ? `Scan1: ${cur.s1} → Burst5: ${cur.nAP}` : '';
    document.getElementById('calBadge').textContent = d.calibrated_m && d.calibrated_h ? '3D-Meter + Höhe aktiv' : 'Teilkalibriert';

    ['520','580','640'].forEach(k => {
      const el = document.getElementById('th' + k);
      if (el) el.className = Math.abs(d.thresh - Number(k)/100) < 0.2 ? 'active' : '';
    });
    ['auto','1','2','3'].forEach(k => {
      const el = document.getElementById('pl' + k);
      if (el) el.className = String(d.planes_mode) === k ? 'active' : '';
    });

    renderMap();

    document.getElementById('bars').innerHTML = d.aps.map((ap, i) => {
      const val = cur.v[String(ap.id)];
      const hits = cur.h ? cur.h[String(ap.id)] : null;
      const pct = val != null ? Math.max(4, Math.min(100, (val + 96) / 58 * 100)) : 0;
      const col = PAL[i % PAL.length];
      return `<div class="bar-row">
        <div class="bar-lbl">${ap.name}</div>
        <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${col}"></div></div>
        <div class="bar-val">${val != null ? val + ' dBm' + (hits ? ' (' + hits + '×)' : '') : '—'}</div>
      </div>`;
    }).join('');

    const rkMap = {};
    (d.ranking || []).forEach(rk => rkMap[rk.name] = rk);
    const spotList = d.spots || [];
    document.getElementById('spotTable').innerHTML = spotList.length ? `
      <table class="spot-tbl">
        <thead>
          <tr>
            <th title="Erkannter Messpunkt (Klick übernimmt Spot ins Kalibrierungs-Formular)">Spot</th>
            <th title="Anzahl statischer burst5_tsf-Scans an diesem Spot (Bewegungs-Samples ausgeblendet)">Scans</th>
            <th title="3D-Streuung: Median-Abstand der Einzel-Scans um den Spot-Mittelpunkt (kleiner = stabiler)">Streuung</th>
            <th title="Höhe über Boden (0,00 m). ✓ = fest hinterlegt, ? = automatisch geschätzt">Höhe</th>
            <th title="Aktueller Live-3D-Abstand zwischen Kindle und diesem Spot in Metern">Abstand</th>
            <th title="Wahrscheinlichkeit, wie gut der aktuelle WLAN-Fingerabdruck zu diesem Spot passt">Match</th>
          </tr>
        </thead>
        <tbody>${spotList.map(sp => {
          const rk = rkMap[sp.name] || {};
          const col = PAL[(sp.id - 1) % PAL.length];
          const isFixed = sp.h_true != null;
          const hTag = `${sp.cz.toFixed(2)} m ${isFixed ? '✓' : '?'}`;
          const distTxt = rk.meters != null ? `${rk.meters.toFixed(2)} m` : '—';
          const probTxt = `${rk.prob ?? 0}%`;
          return `<tr onclick="selectSpotForCal('${sp.name}')" title="Klicken, um ${sp.name} unten zum Kalibrieren auszuwählen">
            <td><strong style="color:${col};">● ${sp.name}</strong></td>
            <td title="${sp.count} statische Scans (${sp.first}–${sp.last})">${sp.count}×</td>
            <td title="Median-Streuung der ${sp.count} Scans um den 3D-Anker: ±${sp.scatter_m} m">±${sp.scatter_m} m</td>
            <td title="${isFixed ? 'Fest eingetragene Höhe' : 'Automatisch geschätzte Höhe'}: ${sp.cz.toFixed(2)} m">${hTag}</td>
            <td title="Live-3D-Abstand vom aktuellen Kindle zu ${sp.name}: ${distTxt}"><strong>${distTxt}</strong></td>
            <td title="WLAN-Ähnlichkeit zum aktuellen Scan: ${probTxt}">${probTxt}</td>
          </tr>`;
        }).join('')}</tbody>
      </table>` : '<div class="sub">Noch keine Spots erkannt.</div>';

    // Populate calibration dropdowns while preserving user selection (always include next Spot N+1)
    const maxId = spotList.reduce((m, s) => Math.max(m, s.id || 0), 0);
    const nextSpot = `Spot ${maxId + 1}`;
    const savedNames = Object.keys(d.spot_heights || {});
    const names = [...new Set([...spotList.map(s => s.name), ...savedNames, nextSpot])];
    if (names.length) {
      const fillSel = (id, defVal) => {
        const el = document.getElementById(id);
        const prev = el.value;
        el.innerHTML = names.map(n => `<option value="${n}">${n === nextSpot ? n + ' (neu)' : n}</option>`).join('');
        el.value = names.includes(prev) ? prev : (names.includes(defVal) ? defVal : names[names.length - 1]);
      };
      const uncal = spotList.find(s => s.h_true == null);
      const defTarget = uncal ? uncal.name : nextSpot;
      const tIdx = names.indexOf(defTarget);
      const defPrev = tIdx > 0 ? names[tIdx - 1] : names[0];
      fillSel('calSpot', defTarget);
      fillSel('linkA', defPrev);
      fillSel('linkB', defTarget);
    }

    const rj = d.record_job || {};
    const recBtn = document.getElementById('recBtn');
    const recEl = document.getElementById('recState');
    if (rj.active) {
      recBtn.textContent = `Stop (${rj.rem_s}s)`;
      recBtn.className = 'active';
      recEl.textContent = `360°-Scan ${rj.name}: ${rj.rem_s}s (+${rj.added})`;
      recEl.style.color = '#38bdf8';
    } else {
      recBtn.textContent = '360°-Scan (45 s)';
      recBtn.className = '';
    }

    document.getElementById('apTable').innerHTML = (d.ap_positions || []).slice(0, 6).map(a =>
      `<div class="rank-row">
        <span style="color:#fde68a;">◆ ${a.name}</span>
        <span style="font-family:monospace;font-size:11.5px;">${a.map_m} m · h≈${a.z.toFixed(1)}m · max ${a.rmax} · R²=${a.r2.toFixed(2)}</span>
      </div>`
    ).join('');

    const edges = d.cal_edges || [];
    const activeNames = new Set(spotList.map(s => s.name));
    const pendingH = Object.entries(d.spot_heights || {}).filter(([k]) => !activeNames.has(k));
    const pendingLinks = (d.meter_links || []).filter(l => !activeNames.has(l.a) || !activeNames.has(l.b));
    let linkHtml = edges.length
      ? 'Referenzen: ' + edges.map(e => `<span style="display:inline-flex;align-items:center;gap:3px;background:#0b1326;border:1px solid #1e293b;border-radius:4px;padding:1px 5px;margin:2px 3px 0 0;">${e.a}↔${e.b}: ${e.true_m}m (Ist ${e.fit_m}m) <a href="#" onclick="delMeterLink('${e.a}','${e.b}');return false;" style="color:#fb7185;text-decoration:none;font-weight:700;" title="Entfernen">×</a></span>`).join(' ')
      : 'Noch keine Abstände eingetragen.';
    if (pendingH.length || pendingLinks.length) {
      const pTxt = [
        ...pendingH.map(([k, h]) => `${k} (h=${Number(h).toFixed(2)}m)`),
        ...pendingLinks.map(l => `${l.a}↔${l.b}: ${l.meters}m`)
      ].join(' · ');
      linkHtml += `<div style="margin-top:4px;color:#fbbf24;">Vorgemerkt (wartet auf ≥6 ruhige Scans): ${pTxt}</div>`;
    }
    document.getElementById('linksList').innerHTML = linkHtml;
  } catch (e) {}
}
refresh();
setInterval(refresh, 4000);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/data"):
            with state_lock:
                snap = dict(latest_payload)
            self._send_json(snap)
        else:
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/config":
            if "thresh" in qs:
                try:
                    config["thresh"] = max(1.0, min(8.0, float(qs["thresh"][0])))
                except Exception:
                    pass
            if "planes" in qs and qs["planes"][0] in ("auto", "1", "2", "3"):
                config["planes_mode"] = qs["planes"][0]
            recompute_now()
            self._send_json({"ok": True, **config})
        elif parsed.path == "/api/set_height":
            sp = (qs.get("spot", [""])[0]).strip()
            try:
                h = float(qs.get("h", ["nan"])[0])
            except Exception:
                h = float("nan")
            if sp and not math.isnan(h):
                spot_heights[sp] = round(h, 3)
                save_learned()
                recompute_now()
            self._send_json({"ok": True, "heights": spot_heights})
        elif parsed.path == "/api/link_meters":
            a = (qs.get("a", [""])[0]).strip()
            b = (qs.get("b", [""])[0]).strip()
            try:
                m = float(qs.get("m", ["0"])[0])
            except Exception:
                m = 0.0
            if a and b and a != b and m > 0:
                meter_links[:] = [l for l in meter_links if {l["a"], l["b"]} != {a, b}]
                meter_links.append({"a": a, "b": b, "meters": m})
                save_learned()
                recompute_now()
            self._send_json({"ok": True, "links": meter_links})
        elif parsed.path == "/api/save_spot":
            sp = (qs.get("spot", [""])[0]).strip()
            changed = False
            if sp and "h" in qs:
                try:
                    h = float(qs["h"][0])
                    if not math.isnan(h):
                        spot_heights[sp] = round(h, 3)
                        changed = True
                except Exception:
                    pass
            a = (qs.get("a", [""])[0]).strip()
            b = (qs.get("b", [""])[0]).strip()
            if a and b and a != b and "m" in qs:
                try:
                    m = float(qs["m"][0])
                    if m > 0:
                        meter_links[:] = [l for l in meter_links if {l["a"], l["b"]} != {a, b}]
                        meter_links.append({"a": a, "b": b, "meters": m})
                        changed = True
                except Exception:
                    pass
            if changed:
                save_learned()
                recompute_now()
            self._send_json({"ok": True, "heights": spot_heights, "links": meter_links})
        elif parsed.path == "/api/delete_link":
            a = (qs.get("a", [""])[0]).strip()
            b = (qs.get("b", [""])[0]).strip()
            if a and b:
                meter_links[:] = [l for l in meter_links if {l["a"], l["b"]} != {a, b}]
                save_learned()
                recompute_now()
            self._send_json({"ok": True, "links": meter_links})
        elif parsed.path == "/api/record":
            action = (qs.get("action", ["start"])[0]).strip()
            if action == "stop":
                record_job["active"] = False
            else:
                name = (qs.get("name", ["Spot"])[0]).strip() or "Spot"
                try:
                    dur = max(15, min(120, int(qs.get("dur", ["45"])[0])))
                except Exception:
                    dur = 45
                record_job.update({"active": True, "name": name, "end_ts": time.time() + dur, "last_seq": 0, "added": 0})
            recompute_now()
            self._send_json({"ok": True, "record_job": record_job})
        else:
            self._send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="3D Metric Wi-Fi Positioning & Calibration Server")
    parser.add_argument("--host", default=HOST, help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=PORT, help="Bind port (default 8765)")
    parser.add_argument("--kindle", default=KINDLE_HOST, help="SSH target e.g. root@192.168.1.50 (or KINDLE_HOST env)")
    parser.add_argument("--remote-file", default=REMOTE_FILE, help="Remote JSONL path on Kindle")
    parser.add_argument("--data-dir", default=DATA_DIR, help="Directory for local cache & learned_spots_b5.json")
    args = parser.parse_args()

    HOST = args.host
    PORT = args.port
    KINDLE_HOST = args.kindle
    REMOTE_FILE = args.remote_file
    DATA_DIR = args.data_dir
    LOCAL_CACHE = os.path.join(DATA_DIR, "wifi_survey_live.jsonl")
    LEARNED_FILE = os.path.join(DATA_DIR, "learned_spots_b5.json")
    os.makedirs(DATA_DIR, exist_ok=True)

    load_learned()
    t = threading.Thread(target=poller_loop, daemon=True)
    t.start()
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"3D Metric Wi-Fi server listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
