#!/usr/bin/env python3
"""Offline benchmark & optimizer for the 3D Wi-Fi positioning algorithm.

Runs purely on a local JSONL survey + learned_spots JSON (never committed to Git)
and evaluates:
  1. Static spot segmentation & within-spot RF stability
  2. Distance metrics (baseline weighted RMS vs. Huber/L1, shared-weighted, zero-mean hybrid)
  3. Direct full-RF anchor geometry vs. 3D-MDS anchor geometry
  4. Coordinate mapping:
       - Baseline: 3D MDS + global Ridge 4x3 affine
       - Hybrid:   3D MDS + Affine + RBF residual warp
       - Direct:   Full-RF Kernel Ridge Regression (KRR) + Softmax k-NN blend
  5. Leave-One-Spot-Out (LOSO) 3D & height error, within-spot scatter (median / P90),
     and Leave-One-Sample-Out spot classification accuracy.
"""
import argparse
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import wifi_3d_server as srv  # noqa: E402


def load_dataset(jsonl_path, learned_path):
    rows = []
    with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if r.get("mode") == srv.ACTIVE_MODE:
                    rows.append(r)
            except Exception:
                pass
    by_seq = {r["seq"]: r for r in rows}
    rows = [by_seq[q] for q in sorted(by_seq)]

    heights, links = {}, []
    if learned_path and os.path.exists(learned_path):
        with open(learned_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        heights = data.get("heights", {})
        links = data.get("links", [])
    return rows, heights, links


def build_samples(rows, smooth_win=3):
    ap_counts = Counter()
    samples = []
    for r in rows:
        by_phys = defaultdict(list)
        hits_phys = defaultdict(int)
        for ap in r.get("aps", []):
            v = srv.fix_rssi(ap.get("rssi"))
            if v is None:
                continue
            k = srv.phys_key(ap["bssid"], ap.get("freq", 0))
            h = max(1, int(ap.get("hits", 1)))
            by_phys[k].extend([v] * h)
            hits_phys[k] += h
        vec = {k: round(statistics.median(vs), 1) for k, vs in by_phys.items()}
        for k in vec:
            ap_counts[k] += 1
        samples.append({"seq": r["seq"], "t": r["iso"][11:], "vec": vec, "hits": dict(hits_phys)})

    min_hits = max(3, int(len(samples) * 0.05)) if len(samples) >= 15 else 1
    stable_aps = {k for k, c in ap_counts.items() if c >= min_hits} or set(ap_counts.keys())

    svecs = []
    for i in range(len(samples)):
        sub = samples[max(0, i - smooth_win + 1):i + 1]
        kc = Counter()
        kv = defaultdict(list)
        for w in sub:
            for k, v in w["vec"].items():
                if k in stable_aps:
                    kc[k] += 1
                    kv[k].append(v)
        need = 2 if len(sub) >= 2 else 1
        svecs.append({k: round(statistics.median(vs), 1) for k, vs in kv.items() if kc[k] >= need})
    return samples, svecs, stable_aps, ap_counts


def dist_huber_hybrid(v1, v2, stable_aps=None, floor=-92.0, delta=6.0, alpha_rel=0.25, ap_weights=None):
    """Robust Huber + relative-pattern (orientation-invariant) + soft-missing distance."""
    if stable_aps is not None:
        k1 = {k: v for k, v in v1.items() if k in stable_aps}
        k2 = {k: v for k, v in v2.items() if k in stable_aps}
    else:
        k1, k2 = v1, v2
    keys = set(k1) | set(k2)
    if not keys:
        return 0.0

    # Absolute robust Huber distance with softened dropout penalty for weak APs
    loss_sum, w_sum = 0.0, 0.0
    shared = []
    for k in keys:
        in1, in2 = k in k1, k in k2
        a = k1.get(k, floor)
        b = k2.get(k, floor)
        sig_w = max(0.30, min(1.0, (max(a, b) - floor) / 30.0))
        if ap_weights and k in ap_weights:
            sig_w *= ap_weights[k]
        if in1 and in2:
            shared.append((a, b, sig_w))
            d = min(20.0, abs(a - b))
        else:
            # Missing AP: if present value is already near noise floor, down-weight dropout artifact
            present = a if in1 else b
            miss_scale = max(0.25, min(1.0, (present - (floor + 3.0)) / 14.0))
            sig_w *= miss_scale
            d = min(16.0, max(0.0, present - floor))
        # Pseudo-Huber / Huber
        h_loss = (d * d) if d <= delta else (2.0 * delta * d - delta * delta)
        loss_sum += sig_w * h_loss
        w_sum += sig_w
    d_abs = math.sqrt(loss_sum / (w_sum or 1.0))

    # Relative (mean-centered) distance on shared APs -> reduces uniform body/rotation shadowing
    if alpha_rel > 0 and len(shared) >= 3:
        ws = sum(w for _, _, w in shared) or 1.0
        ma = sum(a * w for a, _, w in shared) / ws
        mb = sum(b * w for _, b, w in shared) / ws
        rel_sq = sum(w * min(18.0, abs((a - ma) - (b - mb))) ** 2 for a, b, w in shared) / ws
        d_rel = math.sqrt(rel_sq)
        return (1.0 - alpha_rel) * d_abs + alpha_rel * d_rel
    return d_abs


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


def segment_spots(svecs, stable_aps, dist_fn, thresh=5.4):
    n = len(svecs)
    d_adj = [dist_fn(svecs[i], svecs[i + 1], stable_aps) for i in range(n - 1)]
    is_quiet = [((d_adj[i - 1] if i > 0 else 0.0) <= 3.6 and (d_adj[i] if i < n - 1 else 0.0) <= 3.6) for i in range(n)]
    static_runs = []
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

    merged_runs = []
    for run in static_runs:
        if merged_runs:
            prev = merged_runs[-1]
            gap = run[0] - prev[-1] - 1
            if gap <= 18:
                vp = median_vec([svecs[idx] for idx in prev])
                vr = median_vec([svecs[idx] for idx in run])
                if dist_fn(vp, vr, stable_aps) <= thresh:
                    merged_runs[-1] = prev + run
                    continue
        merged_runs.append(run)
    return merged_runs


def median_vec(vecs, min_frac=0.35):
    kv = defaultdict(list)
    kc = Counter()
    for v in vecs:
        for k, val in v.items():
            kc[k] += 1
            kv[k].append(val)
    need = max(1, len(vecs) * min_frac)
    return {k: round(statistics.median(vs), 1) for k, vs in kv.items() if kc[k] >= need}


def compute_ap_reliability_weights(spot_members, svecs, stable_aps):
    """Weight APs by Fisher-like between-spot spread vs. within-spot noise."""
    weights = {}
    for k in stable_aps:
        within_vars = []
        spot_meds = []
        for idxs in spot_members.values():
            vs = [svecs[i][k] for i in idxs if k in svecs[i]]
            if len(vs) >= 3:
                med = statistics.median(vs)
                spot_meds.append(med)
                mad = statistics.median(abs(x - med) for x in vs)
                within_vars.append(max(0.8, 1.4826 * mad))
        if len(spot_meds) >= 2 and within_vars:
            between = max(spot_meds) - min(spot_meds)
            within = statistics.mean(within_vars)
            snr = between / (within + 1.0)
            weights[k] = max(0.35, min(1.8, 0.4 + 0.18 * snr))
        else:
            weights[k] = 0.7
    return weights


def solve_anchors_direct_rf(spot_vecs, rf_anchors_mds, heights_map, links_list, dist_fn, stable_aps, use_direct_rf=True):
    """Solve 3D anchor coordinates using direct full-RF pairwise distances + power-law scale."""
    names = sorted(spot_vecs.keys(), key=lambda s: int(s.split()[-1]) if s.split()[-1].isdigit() else 0)
    known_d = {}
    for lnk in links_list:
        a, b = lnk.get("a"), lnk.get("b")
        m = float(lnk.get("meters", 0) or 0)
        if a in spot_vecs and b in spot_vecs and a != b and m > 0:
            known_d[(a, b)] = known_d[(b, a)] = m

    rf_d = {}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if use_direct_rf:
                d = dist_fn(spot_vecs[a], spot_vecs[b], stable_aps)
            else:
                ca, cb = rf_anchors_mds[a], rf_anchors_mds[b]
                d = math.sqrt(sum((ca[k] - cb[k]) ** 2 for k in range(3)))
            rf_d[(a, b)] = rf_d[(b, a)] = d

    # Fit scale s0 (meters per RF unit) on known links
    num_s, den_s = 0.0, 0.0
    for (a, b), dm in known_d.items():
        if a < b and rf_d.get((a, b), 0) > 0.05:
            num_s += rf_d[(a, b)] * dm
            den_s += rf_d[(a, b)] ** 2
    s0 = (num_s / den_s) if den_s > 0 else 0.58

    # Check correlation between rf_d and known_d
    link_pairs = [(rf_d[(a, b)], dm) for (a, b), dm in known_d.items() if a < b]
    rf_mae = statistics.mean(abs(r * s0 - dm) for r, dm in link_pairs) if link_pairs else 0.0

    # Initialize from MDS scaled by s0 (good global layout) + exact known heights
    known_h = [p for p in names if p in heights_map]
    default_h = statistics.mean(heights_map[p] for p in known_h) if known_h else 0.0
    pos = {
        p: [
            rf_anchors_mds[p][0] * s0,
            rf_anchors_mds[p][1] * s0,
            float(heights_map[p]) if p in heights_map else default_h,
        ]
        for p in names
    }

    lr = 0.0020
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
                    tgt, w = max(0.4, rf_d[(a, b)] * s0), 1.4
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

    # Canonical frame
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

    edge_errs = []
    for (a, b), dm in known_d.items():
        if a < b:
            pa, pb = pos[a], pos[b]
            fit = math.sqrt(sum((pa[k] - pb[k]) ** 2 for k in range(3)))
            edge_errs.append(abs(fit - dm))
    return {p: tuple(pos[p]) for p in names}, s0, rf_mae, max(edge_errs) if edge_errs else 0.0


def predict_krr_full_rf(query_vecs, anchor_vecs, anchor_pos, dist_fn, stable_aps, sigma=4.2, lam=0.04):
    """Kernel Ridge Regression directly in full-dimensional RF space (with Gaussian RBF kernel)."""
    names = list(anchor_vecs.keys())
    m = len(names)
    K = [[0.0] * m for _ in range(m)]
    inv2s2 = 1.0 / (2.0 * sigma * sigma)
    for i in range(m):
        K[i][i] = 1.0 + lam
        for j in range(i + 1, m):
            d = dist_fn(anchor_vecs[names[i]], anchor_vecs[names[j]], stable_aps)
            kv = math.exp(-(d * d) * inv2s2)
            K[i][j] = K[j][i] = kv

    # Solve (K + lam I) alpha = Y_centered (center Y so far points revert gracefully to centroid)
    mean_y = [statistics.mean(anchor_pos[n][c] for n in names) for c in range(3)]
    alphas = []
    for c in range(3):
        y = [anchor_pos[n][c] - mean_y[c] for n in names]
        alphas.append(solve_linear(K, y))

    preds = []
    for v in query_vecs:
        ks = [math.exp(-(dist_fn(v, anchor_vecs[n], stable_aps) ** 2) * inv2s2) for n in names]
        out = [mean_y[c] + sum(ks[i] * alphas[c][i] for i in range(m)) for c in range(3)]
        preds.append(tuple(out))
    return preds


def predict_knn_softmax(query_vecs, anchor_vecs, anchor_pos, dist_fn, stable_aps, tau=1.6, top_k=4):
    """Localized Softmax-weighted k-NN directly in full-dimensional RF space."""
    names = list(anchor_vecs.keys())
    preds = []
    for v in query_vecs:
        ds = sorted((dist_fn(v, anchor_vecs[n], stable_aps), n) for n in names)[:top_k]
        d0 = ds[0][0]
        ws = [math.exp(-(d - d0) / tau) for d, _ in ds]
        sw = sum(ws) or 1.0
        out = [sum(anchor_pos[n][c] * w for (_, n), w in zip(ds, ws)) / sw for c in range(3)]
        preds.append(tuple(out))
    return preds


def predict_hybrid_affine_rbf(query_rf, query_vecs, anchor_rf, anchor_vecs, anchor_pos, dist_fn, stable_aps, sigma=4.0, lam=0.05):
    """Global 3D Ridge Affine (from MDS) + Full-RF Kernel Ridge Residual Correction."""
    names = list(anchor_vecs.keys())
    m = len(names)
    U = [[anchor_rf[p][0], anchor_rf[p][1], anchor_rf[p][2], 1.0] for p in names]
    Y = [anchor_pos[p] for p in names]
    ridge = 0.12
    A = [[sum(U[r][a] * U[r][b] for r in range(m)) for b in range(4)] for a in range(4)]
    for d_i in range(3):
        A[d_i][d_i] += ridge
    W = [[0.0] * 3 for _ in range(4)]
    for col in range(3):
        bvec = [sum(U[r][a] * Y[r][col] for r in range(m)) for a in range(4)]
        sol = solve_linear(A, bvec)
        for a in range(4):
            W[a][col] = sol[a]

    # Residuals at anchors
    res = {}
    for p in names:
        u = [anchor_rf[p][0], anchor_rf[p][1], anchor_rf[p][2], 1.0]
        aff = [sum(u[a] * W[a][c] for a in range(4)) for c in range(3)]
        res[p] = tuple(anchor_pos[p][c] - aff[c] for c in range(3))

    # KRR on residuals in full RF space
    K = [[0.0] * m for _ in range(m)]
    inv2s2 = 1.0 / (2.0 * sigma * sigma)
    for i in range(m):
        K[i][i] = 1.0 + lam
        for j in range(i + 1, m):
            d = dist_fn(anchor_vecs[names[i]], anchor_vecs[names[j]], stable_aps)
            K[i][j] = K[j][i] = math.exp(-(d * d) * inv2s2)
    alphas = [solve_linear(K, [res[n][c] for n in names]) for c in range(3)]

    preds = []
    for u_raw, v in zip(query_rf, query_vecs):
        u = [u_raw[0], u_raw[1], u_raw[2], 1.0]
        aff = [sum(u[a] * W[a][c] for a in range(4)) for c in range(3)]
        ks = [math.exp(-(dist_fn(v, anchor_vecs[n], stable_aps) ** 2) * inv2s2) for n in names]
        out = [aff[c] + sum(ks[i] * alphas[c][i] for i in range(m)) for c in range(3)]
        preds.append(tuple(out))
    return preds


def eval_spot_classification(spot_members, svecs, stable_aps, dist_fn):
    """Leave-One-Sample-Out nearest-spot classification accuracy + margin ratio."""
    # Precompute spot prototype vectors excluding the test sample
    correct = 0
    total = 0
    margins = []
    spot_ids = sorted(spot_members.keys())
    full_vecs = {sid: median_vec([svecs[i] for i in idxs]) for sid, idxs in spot_members.items()}
    for sid in spot_ids:
        idxs = spot_members[sid]
        for i in idxs:
            # Leave-one-out prototype for own spot (only rebuild if small, fast enough for <=300 samples)
            others = [svecs[j] for j in idxs if j != i]
            own_vec = median_vec(others) if others else full_vecs[sid]
            ds = []
            for osid in spot_ids:
                pv = own_vec if osid == sid else full_vecs[osid]
                ds.append((dist_fn(svecs[i], pv, stable_aps), osid))
            ds.sort(key=lambda x: x[0])
            if ds[0][1] == sid:
                correct += 1
            if len(ds) >= 2 and ds[0][0] > 1e-6:
                margins.append(ds[1][0] / ds[0][0])
            total += 1
    acc = 100.0 * correct / (total or 1)
    med_margin = statistics.median(margins) if margins else 0.0
    return round(acc, 2), round(med_margin, 2)


def run_benchmark(jsonl_path, learned_path):
    rows, heights, links = load_dataset(jsonl_path, learned_path)
    print(f"Dataset: {len(rows)} burst5_tsf rows | heights={len(heights)} | links={len(links)}")
    if not rows:
        return

    samples, svecs3, stable_aps, _ = build_samples(rows, smooth_win=3)
    _, svecs5, _, _ = build_samples(rows, smooth_win=5)

    # 1. Baseline segmentation
    runs = segment_spots(svecs3, stable_aps, srv.dist_prec, thresh=5.4)
    static_idx = [i for r in runs for i in r]
    spot_members = {sid: r for sid, r in enumerate(runs, 1)}
    print(f"Detected static spots: {len(runs)} ({len(static_idx)}/{len(rows)} static samples)")
    for sid, r in spot_members.items():
        sname = f"Spot {sid}"
        print(f"  {sname}: n={len(r):3d}  {samples[r[0]]['t']}..{samples[r[-1]]['t']}  h={heights.get(sname)}")

    # Compute AP reliability weights
    ap_w = compute_ap_reliability_weights(spot_members, svecs3, stable_aps)

    # 2. Distance metric comparison (LOSO sample classification + separation margin)
    dist_variants = [
        ("baseline_wRMS (win=3)", svecs3, srv.dist_prec),
        ("baseline_wRMS (win=5)", svecs5, srv.dist_prec),
        ("huber_softmiss (win=3)", svecs3, lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.0)),
        ("huber+rel25 (win=3)", svecs3, lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.25)),
        ("huber+rel25+apW (win=3)", svecs3, lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.25, ap_weights=ap_w)),
        ("huber+rel25+apW (win=5)", svecs5, lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.25, ap_weights=ap_w)),
    ]

    print("\n--- 1) Distance Metric Benchmark (Leave-One-Sample-Out Spot Classification) ---")
    for name, sv, dfn in dist_variants:
        acc, margin = eval_spot_classification(spot_members, sv, stable_aps, dfn)
        print(f"  {name:28s} | Acc = {acc:6.2f}% | Sep-Margin = {margin:.2f}x")

    # 3. Anchor solver comparison (MDS-d vs Direct full-RF-d)
    svecs_static = [svecs3[i] for i in static_idx]
    coords_rf_st, _, _, _ = srv.compute_mds_3d(svecs_static, stable_aps)
    st_map = {orig_i: k for k, orig_i in enumerate(static_idx)}
    rf_anchors_mds = {
        f"Spot {sid}": (
            statistics.mean(coords_rf_st[st_map[i]][0] for i in idxs),
            statistics.mean(coords_rf_st[st_map[i]][1] for i in idxs),
            statistics.mean(coords_rf_st[st_map[i]][2] for i in idxs),
        )
        for sid, idxs in spot_members.items()
    }
    spot_vecs3 = {f"Spot {sid}": median_vec([svecs3[i] for i in idxs]) for sid, idxs in spot_members.items()}
    huber_soft_fn = lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.0)
    huber_fn = lambda a, b, s: dist_huber_hybrid(a, b, s, alpha_rel=0.25, ap_weights=ap_w)

    anc_mds, s0_mds, mae_mds, emax_mds = solve_anchors_direct_rf(
        spot_vecs3, rf_anchors_mds, heights, links, srv.dist_prec, stable_aps, use_direct_rf=False
    )
    anc_drf, s0_drf, mae_drf, emax_drf = solve_anchors_direct_rf(
        spot_vecs3, rf_anchors_mds, heights, links, srv.dist_prec, stable_aps, use_direct_rf=True
    )
    anc_hsoft, s0_hsoft, mae_hsoft, emax_hsoft = solve_anchors_direct_rf(
        spot_vecs3, rf_anchors_mds, heights, links, huber_soft_fn, stable_aps, use_direct_rf=True
    )
    anc_hub, s0_hub, mae_hub, emax_hub = solve_anchors_direct_rf(
        spot_vecs3, rf_anchors_mds, heights, links, huber_fn, stable_aps, use_direct_rf=True
    )
    print("\n--- 2) Anchor Geometry (RF-to-Meter Link Fidelity before Optimization) ---")
    print(f"  3D-MDS distances      | s0={s0_mds:.3f} | RF->m Link MAE={mae_mds:.2f}m | Solved max edge err={emax_mds:.3f}m")
    print(f"  Direct full-RF wRMS   | s0={s0_drf:.3f} | RF->m Link MAE={mae_drf:.2f}m | Solved max edge err={emax_drf:.3f}m")
    print(f"  Direct Huber-SoftMiss | s0={s0_hsoft:.3f} | RF->m Link MAE={mae_hsoft:.2f}m | Solved max edge err={emax_hsoft:.3f}m")
    print(f"  Direct Huber+Rel+apW  | s0={s0_hub:.3f} | RF->m Link MAE={mae_hub:.2f}m | Solved max edge err={emax_hub:.3f}m")

    # 4. Coordinate Mapping Benchmark (Within-Spot Scatter & Leave-One-Spot-Out 3D/Height Error)
    print("\n--- 3) 3D Mapping Benchmark (Within-Spot Scatter & Leave-One-Spot-Out Error) ---")
    # Baseline: current server align_rf_to_real_meters_3d
    coords_m_base, anchor_m_base, _, _, _, _ = srv.align_rf_to_real_meters_3d(
        coords_rf_st, rf_anchors_mds, heights, links
    )

    def eval_mapper(label, pred_all, anchor_map, loso_fn):
        sc_3d, sc_h = [], []
        per_spot_med = []
        for sid, idxs in spot_members.items():
            sn = f"Spot {sid}"
            am = anchor_map[sn]
            errs = [math.sqrt(sum((pred_all[st_map[i]][c] - am[c]) ** 2 for c in range(3))) for i in idxs]
            herrs = [abs(pred_all[st_map[i]][2] - am[2]) for i in idxs]
            sc_3d.extend(errs)
            sc_h.extend(herrs)
            per_spot_med.append(statistics.median(errs))
        sc_3d.sort()
        p90 = sc_3d[int(0.9 * len(sc_3d))]

        # Leave-One-Spot-Out error on calibrated anchors (predict held-out spot anchor from remaining spots)
        loso_3d, loso_h = [], []
        for hold in anchor_map:
            sub_anc = {k: v for k, v in anchor_map.items() if k != hold}
            p_hold = loso_fn(hold, sub_anc)
            true_p = anchor_map[hold]
            loso_3d.append(math.sqrt(sum((p_hold[c] - true_p[c]) ** 2 for c in range(3))))
            loso_h.append(abs(p_hold[2] - true_p[2]))

        print(
            f"  {label:30s} | Scatter Med={statistics.median(sc_3d):.2f}m P90={p90:.2f}m "
            f"(SpotMax={max(per_spot_med):.2f}m) | H-err={statistics.median(sc_h):.2f}m | "
            f"LOSO-3D={statistics.median(loso_3d):.2f}m LOSO-H={statistics.median(loso_h):.2f}m"
        )

    # A) Baseline Affine
    def loso_affine(hold, sub_anc):
        ns = list(sub_anc.keys())
        U = [[rf_anchors_mds[p][0], rf_anchors_mds[p][1], rf_anchors_mds[p][2], 1.0] for p in ns]
        A = [[sum(U[r][a] * U[r][b] for r in range(len(ns))) for b in range(4)] for a in range(4)]
        for d_i in range(3):
            A[d_i][d_i] += 0.08
        u_h = [rf_anchors_mds[hold][0], rf_anchors_mds[hold][1], rf_anchors_mds[hold][2], 1.0]
        out = []
        for col in range(3):
            bvec = [sum(U[r][a] * sub_anc[ns[r]][col] for r in range(len(ns))) for a in range(4)]
            sol = solve_linear(A, bvec)
            out.append(sum(u_h[a] * sol[a] for a in range(4)))
        return tuple(out)

    eval_mapper("A) Baseline MDS+Affine", coords_m_base, anchor_m_base, loso_affine)

    # B) Full-RF KRR (wRMS)
    for sig, lam in [(4.5, 0.05), (6.0, 0.05), (7.5, 0.08)]:
        preds = predict_krr_full_rf(svecs_static, spot_vecs3, anc_drf, srv.dist_prec, stable_aps, sigma=sig, lam=lam)
        eval_mapper(
            f"B) Full-RF KRR s={sig} l={lam}",
            preds,
            anc_drf,
            lambda h, sa, s=sig, l=lam: predict_krr_full_rf(
                [spot_vecs3[h]], {k: spot_vecs3[k] for k in sa}, sa, srv.dist_prec, stable_aps, sigma=s, lam=l
            )[0],
        )

    # C) Full-RF KRR (Huber-SoftMiss)
    for sig, lam in [(5.0, 0.05), (6.5, 0.06), (8.0, 0.08)]:
        preds = predict_krr_full_rf(svecs_static, spot_vecs3, anc_hsoft, huber_soft_fn, stable_aps, sigma=sig, lam=lam)
        eval_mapper(
            f"C) HuberSM KRR s={sig} l={lam}",
            preds,
            anc_hsoft,
            lambda h, sa, s=sig, l=lam: predict_krr_full_rf(
                [spot_vecs3[h]], {k: spot_vecs3[k] for k in sa}, sa, huber_soft_fn, stable_aps, sigma=s, lam=l
            )[0],
        )

    # D) Softmax k-NN (Huber-SoftMiss)
    for tau in (1.2, 1.8):
        preds = predict_knn_softmax(svecs_static, spot_vecs3, anc_hsoft, huber_soft_fn, stable_aps, tau=tau, top_k=4)
        eval_mapper(
            f"D) HuberSM Softmax tau={tau}",
            preds,
            anc_hsoft,
            lambda h, sa, t=tau: predict_knn_softmax(
                [spot_vecs3[h]], {k: spot_vecs3[k] for k in sa}, sa, huber_soft_fn, stable_aps, tau=t, top_k=4
            )[0],
        )

    # E) Hybrid: MDS-Affine + Full-RF Huber-SoftMiss KRR Residual
    for sig, lam in [(5.0, 0.06), (6.5, 0.08)]:
        preds = predict_hybrid_affine_rbf(
            coords_rf_st, svecs_static, rf_anchors_mds, spot_vecs3, anc_hsoft, huber_soft_fn, stable_aps, sigma=sig, lam=lam
        )
        eval_mapper(
            f"E) Hybrid Aff+RBF s={sig} l={lam}",
            preds,
            anc_hsoft,
            lambda h, sa, s=sig, l=lam: predict_hybrid_affine_rbf(
                [rf_anchors_mds[h]], [spot_vecs3[h]],
                {k: rf_anchors_mds[k] for k in sa}, {k: spot_vecs3[k] for k in sa},
                sa, huber_soft_fn, stable_aps, sigma=s, lam=l
            )[0],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Benchmark 3D Wi-Fi positioning algorithms on local survey data")
    parser.add_argument("--jsonl", required=True, help="Path to burst5_tsf JSONL survey")
    parser.add_argument("--learned", default="", help="Path to learned_spots_b5.json")
    args = parser.parse_args()
    run_benchmark(args.jsonl, args.learned)
