/* Native Home Assistant Lovelace 3D Wi-Fi Validation Card for Kindle HA E-Ink Dashboard */
class Kindle3DMapCard extends HTMLElement {
  constructor() {
    super();
    this._config = {};
    this._hass = null;
    this._yaw = 34;
    this._pitch = 30;
    this._zoom = 1.0;
    this._mirrorX = false;
    this._dragging = false;
    this._lastX = 0;
    this._lastY = 0;
    this._domReady = false;
  }

  static getStubConfig() {
    return { type: "custom:kindle-3d-map-card", title: "Kindle 3D-Position (Router = 0,0,0)" };
  }

  setConfig(config) {
    this._config = Object.assign({ title: "Kindle 3D-Position (Router = 0,0,0)" }, config || {});
    this._renderFrame();
  }

  getCardSize() {
    return 6;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._domReady) {
      this._buildDom();
    }
    this._updateAndDraw();
  }

  _findEntities() {
    if (!this._hass || !this._hass.states) return {};
    const states = this._hass.states;
    const keys = Object.keys(states);
    const pick = (cfgKey, suffix) => {
      if (this._config[cfgKey] && states[this._config[cfgKey]]) return states[this._config[cfgKey]];
      const hit = keys.find((k) => k.startsWith("sensor.") && k.endsWith(suffix));
      return hit ? states[hit] : null;
    };
    // Match both EN and DE entity_id suffixes
    const findAny = (cfgKey, suffixes) => {
      if (this._config[cfgKey] && states[this._config[cfgKey]]) return states[this._config[cfgKey]];
      for (const sfx of suffixes) {
        const hit = keys.find((k) => k.startsWith("sensor.") && k.endsWith(sfx));
        if (hit) return states[hit];
      }
      return null;
    };
    return {
      status: findAny("status_entity", ["_wlan_3d_ortung_status", "_wi_fi_3d_tracking_status", "_wifi_tracking_status"]),
      x: findAny("x_entity", ["_position_x"]),
      y: findAny("y_entity", ["_position_y"]),
      z: findAny("z_entity", ["_position_z"]),
      dev: findAny("dev_entity", ["_positions_abweichung", "_position_deviation"]),
    };
  }

  _buildDom() {
    if (this._domReady) return;
    this._domReady = true;
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        ha-card { padding: 14px; overflow: hidden; }
        .hdr { display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
        .title { font-size:15px; font-weight:600; color:var(--primary-text-color); }
        .badge { font-size:11.5px; font-family:monospace; padding:3px 8px; border-radius:999px; background:var(--secondary-background-color); color:var(--primary-text-color); border:1px solid var(--divider-color); }
        .badge.ok { background:rgba(16,185,129,0.18); border-color:#10b981; color:#10b981; }
        .badge.warn { background:rgba(245,158,11,0.18); border-color:#f59e0b; color:#f59e0b; }
        .stats { font-family:monospace; font-size:12px; color:var(--secondary-text-color); margin-bottom:8px; }
        canvas { width:100%; height:360px; background:#070d19; border-radius:8px; display:block; cursor:grab; touch-action:none; }
        canvas:active { cursor:grabbing; }
        .ctrls { display:flex; flex-wrap:wrap; gap:6px; align-items:center; justify-content:space-between; margin-top:8px; }
        .btns { display:flex; flex-wrap:wrap; gap:5px; }
        button { background:var(--secondary-background-color); color:var(--primary-text-color); border:1px solid var(--divider-color); border-radius:6px; padding:4px 9px; font-size:11.5px; cursor:pointer; }
        button:hover { border-color:var(--primary-color); }
        button.active { background:var(--primary-color); color:#fff; border-color:var(--primary-color); }
        .sliders { display:flex; align-items:center; gap:6px; font-size:11.5px; color:var(--secondary-text-color); }
        .pts { margin-top:8px; font-size:11.5px; color:var(--secondary-text-color); display:flex; flex-wrap:wrap; gap:6px; }
        .chip { background:var(--secondary-background-color); border:1px solid var(--divider-color); border-radius:5px; padding:2px 7px; font-family:monospace; }
      </style>
      <ha-card>
        <div class="hdr">
          <div class="title" id="title"></div>
          <span class="badge" id="calBadge">—</span>
        </div>
        <div class="stats" id="stats">Warte auf Positionsdaten...</div>
        <canvas id="cv" width="680" height="360"></canvas>
        <div class="ctrls">
          <div class="btns">
            <button id="vTop">Draufsicht (2D)</button>
            <button id="v3d" class="active">3D</button>
            <button id="vSide">Seitenansicht (Z)</button>
            <button id="vMir">Spiegeln</button>
          </div>
          <div class="sliders">
            <span>Drehen:</span>
            <input id="yaw" type="range" min="0" max="360" value="34" style="width:80px;" />
            <span id="yawLbl">34°</span>
          </div>
        </div>
        <div class="pts" id="ptsList"></div>
      </ha-card>
    `;
    const cv = root.getElementById("cv");
    const setView = (p, y) => {
      this._pitch = Math.max(5, Math.min(89, p));
      this._yaw = ((y % 360) + 360) % 360;
      root.getElementById("yaw").value = Math.round(this._yaw);
      root.getElementById("yawLbl").textContent = Math.round(this._yaw) + "°";
      this._updateAndDraw();
    };
    root.getElementById("vTop").onclick = () => setView(89, this._yaw);
    root.getElementById("v3d").onclick = () => setView(30, this._yaw);
    root.getElementById("vSide").onclick = () => setView(7, this._yaw);
    root.getElementById("vMir").onclick = () => {
      this._mirrorX = !this._mirrorX;
      root.getElementById("vMir").className = this._mirrorX ? "active" : "";
      this._updateAndDraw();
    };
    root.getElementById("yaw").oninput = (e) => setView(this._pitch, Number(e.target.value));
    cv.addEventListener("pointerdown", (e) => { this._dragging = true; this._lastX = e.clientX; this._lastY = e.clientY; });
    window.addEventListener("pointerup", () => { this._dragging = false; });
    window.addEventListener("pointermove", (e) => {
      if (!this._dragging) return;
      const dx = e.clientX - this._lastX, dy = e.clientY - this._lastY;
      this._lastX = e.clientX; this._lastY = e.clientY;
      setView(this._pitch + dy * 0.45, this._yaw + dx * 0.55);
    });
    cv.addEventListener("wheel", (e) => {
      e.preventDefault();
      this._zoom = Math.max(0.45, Math.min(3.5, this._zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
      this._updateAndDraw();
    }, { passive: false });
  }

  _renderFrame() {
    if (this._domReady) this._updateAndDraw();
  }

  _updateAndDraw() {
    if (!this._domReady || !this.shadowRoot) return;
    const root = this.shadowRoot;
    root.getElementById("title").textContent = this._config.title || "Kindle 3D-Position";
    const ent = this._findEntities();

    const numVal = (st) => (st && st.state !== "unavailable" && st.state !== "unknown" ? parseFloat(st.state) : NaN);
    const px = numVal(ent.x), py = numVal(ent.y), pz = numVal(ent.z), pdev = numVal(ent.dev);
    const hasPos = !isNaN(px) && !isNaN(py) && !isNaN(pz);

    const statusAttrs = (ent.status && ent.status.attributes) || {};
    const points = Array.isArray(statusAttrs.points) ? statusAttrs.points : [];
    const links = Array.isArray(statusAttrs.links) ? statusAttrs.links : [];
    const calState = (ent.status && ent.status.state) || "uncalibrated";

    const badge = root.getElementById("calBadge");
    badge.textContent = `${calState} (${points.length} Pkt.)`;
    badge.className = "badge " + (calState === "full_3d" ? "ok" : calState === "partial_2d" ? "" : "warn");

    const posAttrs = (ent.x && ent.x.attributes) || {};
    const distRouter = hasPos ? Math.hypot(px, py, pz) : NaN;
    root.getElementById("stats").textContent = hasPos
      ? `X=${px.toFixed(2)} m · Y=${py.toFixed(2)} m · Z=${pz.toFixed(2)} m · ±${isNaN(pdev) ? "?" : pdev.toFixed(2)} m · Abstand Router=${distRouter.toFixed(2)} m` +
        (posAttrs.nearest_point ? ` · Nähe: ${posAttrs.nearest_point}` : "")
      : "Noch keine Live-Position empfangen.";

    const modeLbl = (m) => (m === "rotation_90_upright" ? "4×90°+H" : m === "rotation_90" ? "4×90°" : "Einfach");
    root.getElementById("ptsList").innerHTML = points.length
      ? points.map((p) => {
          const c = p.x != null && p.y != null ? `(${Number(p.x).toFixed(2)}, ${Number(p.y).toFixed(2)}, ${Number(p.z || 0).toFixed(2)}m)` : "(offen)";
          return `<span class="chip">${p.is_router ? "◆ " : "● "}${p.name || p.id} [${modeLbl(p.mode)}] ${c}</span>`;
        }).join("")
      : '<span class="chip">Noch keine Messpunkte gespeichert (Standard-Annahmen aktiv)</span>';

    const cv = root.getElementById("cv");
    const ctx = cv.getContext("2d");
    const W = cv.width, H = cv.height;
    ctx.clearRect(0, 0, W, H);

    // Collect scene points to fit camera nicely around Router (0,0,0), points, and live Kindle
    const coords = [[0, 0, 0]];
    if (hasPos) coords.push([px, py, pz]);
    points.forEach((p) => {
      if (p.x != null && p.y != null) coords.push([Number(p.x), Number(p.y), Number(p.z || 0)]);
    });

    const xs = coords.map((c) => c[0]), ys = coords.map((c) => c[1]), zs = coords.map((c) => c[2]).concat([0]);
    const midX = (Math.min(...xs) + Math.max(...xs)) / 2;
    const midY = (Math.min(...ys) + Math.max(...ys)) / 2;
    const midZ = (Math.min(...zs) + Math.max(...zs)) / 2;
    let maxR = 2.5;
    coords.forEach((c) => { maxR = Math.max(maxR, Math.hypot(c[0] - midX, c[1] - midY, c[2] - midZ)); });
    const scale = (Math.min(W, H) * 0.36) / maxR;

    const yaw = (this._yaw * Math.PI) / 180;
    const pitch = (this._pitch * Math.PI) / 180;
    const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);

    const proj = (wx, wy, wz) => {
      const dx = (wx - midX) * (this._mirrorX ? -1 : 1);
      const dy = wy - midY;
      const dz = wz - midZ;
      const rx = dx * cy - dy * sy;
      const ry = dx * sy + dy * cy;
      const sx = W / 2 + rx * scale * this._zoom;
      const sy2 = H / 2 - (ry * cp + dz * sp) * scale * this._zoom;
      const depth = -ry * sp + dz * cp;
      return { x: sx, y: sy2, depth };
    };

    // Floor grid (z = 0)
    const gMax = Math.ceil(maxR + 1);
    ctx.strokeStyle = "rgba(148,163,184,0.14)";
    ctx.lineWidth = 1;
    for (let g = -gMax; g <= gMax; g++) {
      const a = proj(g, -gMax, 0), b = proj(g, gMax, 0);
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
      const c = proj(-gMax, g, 0), d = proj(gMax, g, 0);
      ctx.beginPath(); ctx.moveTo(c.x, c.y); ctx.lineTo(d.x, d.y); ctx.stroke();
    }

    // X / Y / Z axes from Router (0,0,0)
    const o = proj(0, 0, 0);
    const drawAxis = (tx, ty, tz, col, lbl) => {
      const p = proj(tx, ty, tz);
      ctx.strokeStyle = col; ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.moveTo(o.x, o.y); ctx.lineTo(p.x, p.y); ctx.stroke();
      ctx.fillStyle = col; ctx.font = "600 11px monospace";
      ctx.fillText(lbl, p.x + 4, p.y + 3);
    };
    drawAxis(2.0, 0, 0, "#38bdf8", "+X (m)");
    drawAxis(0, 2.0, 0, "#34d399", "+Y (m)");
    drawAxis(0, 0, 1.5, "#fbbf24", "+Z (m)");

    // Dashed line from Router (0,0,0) to live Kindle
    if (hasPos) {
      const kp = proj(px, py, pz);
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = "rgba(56,189,248,0.65)";
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(o.x, o.y); ctx.lineTo(kp.x, kp.y); ctx.stroke();
      ctx.restore();
      const mx = (o.x + kp.x) / 2, my = (o.y + kp.y) / 2;
      ctx.fillStyle = "#7dd3fc"; ctx.font = "600 11px monospace";
      ctx.fillText(`${distRouter.toFixed(2)}m`, mx + 4, my - 4);
    }

    // Measured pairwise A <-> B distance links (green)
    const ptById = {};
    points.forEach((p) => { if (p.id && p.x != null && p.y != null) ptById[p.id] = p; });
    links.forEach((lnk) => {
      const pa = ptById[lnk.a], pb = ptById[lnk.b];
      if (!pa || !pb) return;
      const a = proj(Number(pa.x), Number(pa.y), Number(pa.z || 0));
      const b = proj(Number(pb.x), Number(pb.y), Number(pb.z || 0));
      ctx.strokeStyle = "rgba(52,211,153,0.75)";
      ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
      ctx.fillStyle = "#6ee7b7"; ctx.font = "600 10.5px monospace";
      ctx.fillText(`${Number(lnk.meters).toFixed(2)}m`, (a.x + b.x) / 2 + 3, (a.y + b.y) / 2 - 3);
    });

    // Calibration points
    const PAL = { simple: "#a78bfa", rotation_90: "#34d399", rotation_90_upright: "#2dd4bf" };
    points.forEach((p) => {
      if (p.x == null || p.y == null) return;
      const x = Number(p.x), y = Number(p.y), z = Number(p.z || 0);
      const pr = proj(x, y, z);
      const pf = proj(x, y, 0);
      if (Math.abs(z) > 0.05) {
        ctx.strokeStyle = "rgba(148,163,184,0.35)";
        ctx.beginPath(); ctx.moveTo(pf.x, pf.y); ctx.lineTo(pr.x, pr.y); ctx.stroke();
      }
      ctx.fillStyle = p.is_router ? "#fbbf24" : (PAL[p.mode] || "#a78bfa");
      ctx.beginPath(); ctx.arc(pr.x, pr.y, p.is_router ? 6.5 : 5, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = "#0b1120"; ctx.lineWidth = 1.5; ctx.stroke();
      ctx.fillStyle = "#e2e8f0"; ctx.font = "600 11px system-ui,sans-serif";
      ctx.fillText(p.name || p.id, pr.x + 8, pr.y + 3);
    });

    // Router origin marker (0,0,0)
    ctx.strokeStyle = "#fbbf24"; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(o.x - 7, o.y); ctx.lineTo(o.x + 7, o.y); ctx.moveTo(o.x, o.y - 7); ctx.lineTo(o.x, o.y + 7); ctx.stroke();
    ctx.fillStyle = "#fde68a"; ctx.font = "700 11px monospace";
    ctx.fillText("Router (0,0,0)", o.x + 9, o.y - 6);

    // Live Kindle marker + deviation circle
    if (hasPos) {
      const kp = proj(px, py, pz);
      const kf = proj(px, py, 0);
      if (Math.abs(pz) > 0.05) {
        ctx.strokeStyle = "rgba(56,189,248,0.45)"; ctx.lineWidth = 1.2;
        ctx.beginPath(); ctx.moveTo(kf.x, kf.y); ctx.lineTo(kp.x, kp.y); ctx.stroke();
      }
      if (!isNaN(pdev) && pdev > 0) {
        const radPx = Math.max(8, pdev * scale * this._zoom);
        ctx.fillStyle = "rgba(56,189,248,0.14)";
        ctx.strokeStyle = "rgba(56,189,248,0.55)";
        ctx.lineWidth = 1.2;
        ctx.beginPath(); ctx.arc(kp.x, kp.y, radPx, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      }
      ctx.fillStyle = "#38bdf8"; ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(kp.x, kp.y, 6.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      ctx.fillStyle = "#ffffff"; ctx.font = "700 11.5px system-ui,sans-serif";
      ctx.fillText(`Kindle (${px.toFixed(1)}, ${py.toFixed(1)}, ${pz.toFixed(1)}m)`, kp.x + 9, kp.y + 4);
    }

    // Scale bar
    const barPx = Math.max(24, Math.min(140, 1.0 * scale * this._zoom));
    ctx.strokeStyle = "#e2e8f0"; ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(14, H - 16); ctx.lineTo(14 + barPx, H - 16);
    ctx.moveTo(14, H - 21); ctx.lineTo(14, H - 11);
    ctx.moveTo(14 + barPx, H - 21); ctx.lineTo(14 + barPx, H - 11);
    ctx.stroke();
    ctx.fillStyle = "#e2e8f0"; ctx.font = "600 11px monospace";
    ctx.fillText("1,0 m", 14, H - 26);
  }
}

if (!customElements.get("kindle-3d-map-card")) {
  customElements.define("kindle-3d-map-card", Kindle3DMapCard);
}
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "kindle-3d-map-card")) {
  window.customCards.push({
    type: "kindle-3d-map-card",
    name: "Kindle 3D Wi-Fi Map",
    description: "Interactive rotatable 3D Wi-Fi position validation card relative to Router (0,0,0).",
  });
}
