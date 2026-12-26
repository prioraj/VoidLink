/* MyPC Remote — Mobile Controller (Zero-Base64 Binary WebSocket + Sensor Rotation)
 * Features:
 * - Off-main-thread JPEG decoding via createImageBitmap() + canvas
 * - Live stage profiling (capture, encode, host, decode, KB/frame, FPS, RTT)
 * - Midpoint-anchored pinch-to-zoom & smooth panning + live 1.0x reset pill
 * - Touch, Trackpad, Drag toggle, One-tap Right-click, 2-finger scroll
 * - Keyboard & real Windows shortcut combos (Copy/Paste/Undo/Select all/Desktop/Switch/Alt+F4)
 * - Sensor-wise orientation: fullscreen follows phone sensor & opt-in PC display rotation
 * - Single Settings view with Light/Dark/AMOLED + 7 accents & accordions
 *
 * Developed by PRxVoidBorn.
 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function computePinchTransform(state, nextDist, nextMidX, nextMidY) {
    const minScale = 1.0;
    const maxScale = 4.0;
    const scaleRatio = nextDist / Math.max(1, state.startDist);
    const nextScale = Math.max(minScale, Math.min(maxScale, state.startScale * scaleRatio));
    const anchorX = (state.startMidX - state.startTx) / state.startScale;
    const anchorY = (state.startMidY - state.startTy) / state.startScale;
    return {
      scale: nextScale,
      tx: nextMidX - anchorX * nextScale,
      ty: nextMidY - anchorY * nextScale,
    };
  }

  // Compute the exact rendered image box inside a canvas using object-fit: contain.
  function containedRect(boxW, boxH, imgW, imgH) {
    if (!imgW || !imgH || !boxW || !boxH) return { left: 0, top: 0, width: boxW, height: boxH };
    const boxRatio = boxW / boxH;
    const imgRatio = imgW / imgH;
    if (imgRatio > boxRatio) {
      const h = boxW / imgRatio;
      return { left: 0, top: (boxH - h) / 2, width: boxW, height: h };
    }
    const w = boxH * imgRatio;
    return { left: (boxW - w) / 2, top: 0, width: w, height: boxH };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { computePinchTransform, containedRect };
    return;
  }

  const STORAGE_KEY = "mypc_remote_agy_prefs";
  const DEFAULT_PREFS = {
    mode: "AMOLED",
    accent: "Green",
    resolution: "720p",
    preset: "Balanced",
    sensorFullscreen: true,
    syncPcRotate: true,
    controlMode: "direct",
  };

  function loadPrefs() {
    try {
      return Object.assign({}, DEFAULT_PREFS, JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}"));
    } catch (_) {
      return Object.assign({}, DEFAULT_PREFS);
    }
  }
  function savePrefs() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
    } catch (_) {}
  }

  const prefs = loadPrefs();
  const native = window.MyPCNative || null;
  let ws = null;
  let paired = false;
  let deviceTag = "";
  let currentTab = "homeView";
  let lastNonSettingsTab = "homeView";
  let currentFolder = "";
  let dragActive = false;
  let syncPcRotate = prefs.syncPcRotate !== false;
  let currentPcAngle = 0;
  let rotating = false;
  let pendingAngle = null;
  let inCssFullscreen = false;

  function isFullscreenActive() {
    return !!document.fullscreenElement || inCssFullscreen;
  }

  function applyPcAspect(w, h) {
    if (!w || !h) return;
    if (!isFullscreenActive()) {
      stage.style.aspectRatio = `${w} / ${h}`;
      stage.style.maxHeight = h > w ? "62vh" : "";
    } else {
      stage.style.aspectRatio = "auto";
      stage.style.maxHeight = "";
    }
    view.scale = 1; view.tx = 0; view.ty = 0;
    clampView();
  }

  let frameTimer = null;
  let sysTimer = null;
  let pingTimer = null;
  let reconnectTimer = null;
  let fsHideTimer = null;
  let userDisconnected = false;
  let inFlightFrames = 0;
  let activeDecodes = 0;
  const MAX_IN_FLIGHT = 2;
  let lastFrameCostMs = 0;
  let lastDecodeMs = 0;
  let frameCount = 0;
  let fpsWindowStart = performance.now();
  let currentFps = 0;
  let lastRttMs = 0;
  let lastHostMeta = {};
  let pendingBitmap = null;
  let rafScheduled = false;

  const view = { scale: 1, tx: 0, ty: 0 };
  const canvas = $("desktopCanvas");
  const ctx = canvas.getContext("2d", { alpha: false, desynchronized: true });
  const stage = $("canvasStage");

  function applyTheme() {
    document.documentElement.dataset.mode = prefs.mode;
    document.documentElement.dataset.accent = prefs.accent;
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.content = prefs.mode === "Light" ? "#eef2f6" : prefs.mode === "Dark" ? "#0f141b" : "#000000";
    }
    document.querySelectorAll("[data-mode-pick]").forEach((el) => {
      el.classList.toggle("active", el.dataset.modePick === prefs.mode);
    });
    document.querySelectorAll("[data-accent-pick]").forEach((el) => {
      el.classList.toggle("selected", el.dataset.accentPick === prefs.accent);
    });
    $("accentLabel").textContent = prefs.accent;
    $("resolutionSelect").value = prefs.resolution;
    $("presetSelect").value = prefs.preset;
    $("sensorFullscreenChk").checked = !!prefs.sensorFullscreen;
    $("syncPcRotateChk").checked = !!syncPcRotate;
    $("modeToggleBtn").textContent = prefs.controlMode === "direct" ? "Touch" : "Trackpad";
    $("dragToggleBtn").classList.toggle("active", dragActive);
    $("zoomPillBtn").textContent = `${view.scale.toFixed(1)}×`;
  }

  function setOnlineUI(isOnline, label) {
    $("statusDot").classList.toggle("online", isOnline);
    $("statusDot").classList.toggle("offline", !isOnline);
    $("hudStats").classList.toggle("hidden", !isOnline);
    $("connLabel").classList.toggle("hidden", isOnline);
    if (!isOnline) $("connLabel").textContent = label || "Offline";
    if (deviceTag) $("deviceIdLine").textContent = `LAN-only · Device ${deviceTag}`;
  }

  function showTab(tabId) {
    ["pairView", "homeView", "filesView", "systemView", "settingsView"].forEach((id) => {
      $(id).classList.toggle("hidden", id !== tabId);
    });
    currentTab = tabId;
    if (tabId !== "settingsView" && tabId !== "pairView") lastNonSettingsTab = tabId;
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabId);
    });
    $("topNav").classList.toggle("hidden", !paired || tabId === "pairView" || tabId === "settingsView");
    if (paired && tabId === "filesView") loadFiles(currentFolder);
    if (paired && tabId === "systemView") {
      pollSystem();
      loadProcesses();
    }
    if (paired && tabId === "homeView") requestNextFrame(true);
  }

  function clampView() {
    const rect = stage.getBoundingClientRect();
    if (view.scale <= 1.01) {
      view.scale = 1;
      view.tx = 0;
      view.ty = 0;
    } else {
      const minTx = rect.width - rect.width * view.scale;
      const minTy = rect.height - rect.height * view.scale;
      view.tx = Math.max(minTx, Math.min(0, view.tx));
      view.ty = Math.max(minTy, Math.min(0, view.ty));
    }
    canvas.style.transform = `translate3d(${view.tx.toFixed(1)}px, ${view.ty.toFixed(1)}px, 0) scale(${view.scale.toFixed(3)})`;
    const zBtn = $("zoomPillBtn");
    zBtn.textContent = `${view.scale.toFixed(1)}×`;
    zBtn.classList.toggle("hidden", view.scale <= 1.05);
  }

  function schedulePaint(bitmap) {
    if (pendingBitmap && pendingBitmap !== bitmap && pendingBitmap.close) pendingBitmap.close();
    pendingBitmap = bitmap;
    if (rafScheduled) return;
    rafScheduled = true;
    requestAnimationFrame(() => {
      rafScheduled = false;
      const bmp = pendingBitmap;
      pendingBitmap = null;
      if (!bmp) return;
      if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
        canvas.width = bmp.width;
        canvas.height = bmp.height;
        applyPcAspect(bmp.width, bmp.height);
      }
      ctx.drawImage(bmp, 0, 0);
      if (bmp.close) bmp.close();
      $("stageOverlay").classList.add("hidden");
      frameCount++;
      const now = performance.now();
      if (now - fpsWindowStart >= 1000) {
        currentFps = Math.round((frameCount * 1000) / (now - fpsWindowStart));
        frameCount = 0;
        fpsWindowStart = now;
      }
      updateHud();
    });
  }

  function updateHud() {
    $("hudStats").textContent = `${currentFps} fps · ${lastRttMs} ms`;
    const kb = lastHostMeta.bytes ? (lastHostMeta.bytes / 1024).toFixed(1) : "--";
    $("profBackend").textContent = lastHostMeta.backend || "--";
    $("profilerLine").textContent =
      `Capture: ${lastHostMeta.cap_ms ?? "--"} ms · Encode: ${lastHostMeta.enc_ms ?? "--"} ms · ` +
      `Host: ${lastHostMeta.host_ms ?? "--"} ms · Decode: ${lastDecodeMs} ms · ` +
      `Frame: ${kb} KB · FPS: ${currentFps}`;
  }

  function requestNextFrame(force) {
    if (rotating || !ws || ws.readyState !== WebSocket.OPEN) return;
    if (currentTab !== "homeView") return;
    const cap = force ? MAX_IN_FLIGHT : (prefs.preset === "Preview" ? 1 : MAX_IN_FLIGHT);
    if (inFlightFrames >= cap) return;
    inFlightFrames++;
    ws.send(JSON.stringify({
      op: "frame",
      resolution: prefs.resolution,
      preset: prefs.preset,
      force: !!force,
      last_ms: lastFrameCostMs,
    }));
  }

  async function handleBinaryFrame(arrayBuf) {
    const start = performance.now();
    inFlightFrames = Math.max(0, inFlightFrames - 1);
    const viewData = new DataView(arrayBuf);
    const headerLen = viewData.getUint32(0, false);
    const meta = JSON.parse(new TextDecoder().decode(new Uint8Array(arrayBuf, 4, headerLen)));
    lastHostMeta = meta;
    const jpegBlob = new Blob([new Uint8Array(arrayBuf, 4 + headerLen)], { type: "image/jpeg" });

    // Keep 2-slot pipeline full for smooth 50-60 FPS without unbounded latency buildup
    if (prefs.preset === "Preview") {
      clearTimeout(frameTimer);
      frameTimer = setTimeout(() => requestNextFrame(false), 250);
    } else if (activeDecodes < 2) {
      requestNextFrame(false);
    }

    if (activeDecodes >= 2) return; // Drop stale frame rather than stalling behind backlog
    activeDecodes++;
    const d0 = performance.now();
    try {
      const bmp = await createImageBitmap(jpegBlob);
      lastDecodeMs = Math.round((performance.now() - d0) * 10) / 10;
      schedulePaint(bmp);
    } catch (_) {
      const img = new Image();
      const url = URL.createObjectURL(jpegBlob);
      img.onload = () => {
        lastDecodeMs = Math.round((performance.now() - d0) * 10) / 10;
        schedulePaint(img);
        URL.revokeObjectURL(url);
      };
      img.src = url;
    } finally {
      activeDecodes = Math.max(0, activeDecodes - 1);
      if (inFlightFrames < MAX_IN_FLIGHT && prefs.preset !== "Preview") requestNextFrame(false);
    }
    lastFrameCostMs = Math.round(performance.now() - start);
  }

  function connectSession() {
    userDisconnected = false;
    clearTimeout(reconnectTimer);
    if (ws) { try { ws.close(); } catch (_) {} }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/v2/session`);
    ws.binaryType = "arraybuffer";
    setOnlineUI(false, "Connecting…");

    ws.onopen = () => {
      inFlightFrames = 0;
      activeDecodes = 0;
      clearTimeout(reconnectTimer);
      // Send immediate ping so RTT updates right away (never sits at 0 ms)
      ws.send(JSON.stringify({ op: "ping", value: performance.now() }));
      clearInterval(pingTimer);
      pingTimer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ op: "ping", value: performance.now() }));
        }
      }, 2000);
      clearInterval(sysTimer);
      sysTimer = setInterval(pollSystem, 2500);
      pollSystem();
      requestNextFrame(true);
    };

    ws.onmessage = (ev) => {
      if (ev.data instanceof ArrayBuffer) { handleBinaryFrame(ev.data); return; }
      try {
        const msg = JSON.parse(ev.data);
        if (msg.op === "pong" && typeof msg.value === "number") {
          lastRttMs = Math.max(1, Math.round(performance.now() - msg.value));
          updateHud();
        } else if (msg.op === "frame_unchanged") {
          lastHostMeta = msg;
          inFlightFrames = Math.max(0, inFlightFrames - 1);
          clearTimeout(frameTimer);
          frameTimer = setTimeout(() => requestNextFrame(false), 40);
        } else if (msg.op === "hello") {
          deviceTag = (msg.device_id || "").slice(0, 8);
          currentPcAngle = msg.rotation_angle || 0;
          if (msg.displays && msg.displays[0]) applyPcAspect(msg.displays[0].width, msg.displays[0].height);
          setOnlineUI(true, `LAN · ${deviceTag}`);
          $("stageOverlay").classList.add("hidden");
        } else if (msg.op === "rotated") {
          rotating = false;
          currentPcAngle = msg.angle || 0;
          const labels = ["Landscape (0°)", "Portrait (90°)", "Flip L (180°)", "Flip P (270°)"];
          $("rotationStatus").textContent = `PC: ${labels[currentPcAngle] || currentPcAngle}`;
          if (msg.displays && msg.displays[0]) applyPcAspect(msg.displays[0].width, msg.displays[0].height);
          if (pendingAngle !== null) {
            const next = pendingAngle;
            pendingAngle = null;
            if (next !== currentPcAngle) { requestRotate(next); return; }
          }
          requestNextFrame(true);
        } else if (msg.op === "rotation_error") {
          rotating = false;
          pendingAngle = null;
          $("rotationStatus").textContent = msg.message || "Rotation failed.";
          requestNextFrame(true);
        }
      } catch (_) {}
    };

    ws.onclose = (ev) => {
      inFlightFrames = 0;
      activeDecodes = 0;
      clearInterval(pingTimer);
      clearInterval(sysTimer);
      setOnlineUI(false, ev.code === 4001 ? "Revoked" : "Reconnecting…");
      $("reconnectBtn").classList.remove("hidden");
      if (ev.code === 4001) {
        paired = false;
        showTab("pairView");
        $("pairError").textContent = "This device was revoked on the PC. Scan or enter a new code.";
      } else if (paired && !userDisconnected) {
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(() => {
          if (paired && !userDisconnected) connectSession();
        }, 3000);
      }
    };
  }

  function sendWs(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(payload));
  }

  function requestRotate(target) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (rotating) { pendingAngle = target; return; }
    rotating = true;
    inFlightFrames = 0;
    sendWs({ op: "rotate", target, confirm: "primary" });
  }

  // Sensor-wise PC rotation callback fired by Android OrientationEventListener (works even with auto-rotate OFF)
  window.__mypcOnSensorAngle = (angle) => {
    if (!syncPcRotate || !paired || !isFullscreenActive()) return;
    if (angle === currentPcAngle) return;
    requestRotate(angle);
  };

  // Pointer & multitouch gestures
  const pointers = new Map();
  let pinchState = null;
  let longPressTimer = null;
  let downPos = null;
  let lastTapAt = 0;

  function stageCoords(clientX, clientY) {
    const r = stage.getBoundingClientRect();
    return { x: clientX - r.left, y: clientY - r.top };
  }
  function normalizedOnCanvas(clientX, clientY) {
    const r = canvas.getBoundingClientRect();
    const fit = containedRect(r.width, r.height, canvas.width, canvas.height);
    const lx = clientX - r.left - fit.left;
    const ly = clientY - r.top - fit.top;
    return {
      x: Math.max(0, Math.min(1, lx / Math.max(1, fit.width))),
      y: Math.max(0, Math.min(1, ly / Math.max(1, fit.height))),
    };
  }

  window.addEventListener("resize", () => clampView());
  window.addEventListener("orientationchange", () => {
    view.scale = 1; view.tx = 0; view.ty = 0;
    setTimeout(clampView, 120);
  });

  stage.addEventListener("pointerdown", (ev) => {
    stage.setPointerCapture(ev.pointerId);
    const local = stageCoords(ev.clientX, ev.clientY);
    pointers.set(ev.pointerId, { x: local.x, y: local.y, clientX: ev.clientX, clientY: ev.clientY });

    if (pointers.size === 2) {
      clearTimeout(longPressTimer);
      const [a, b] = Array.from(pointers.values());
      pinchState = {
        startDist: Math.hypot(b.x - a.x, b.y - a.y),
        startMidX: (a.x + b.x) / 2,
        startMidY: (a.y + b.y) / 2,
        lastMidY: (a.y + b.y) / 2,
        startScale: view.scale,
        startTx: view.tx,
        startTy: view.ty,
      };
      return;
    }

    downPos = { x: local.x, y: local.y, clientX: ev.clientX, clientY: ev.clientY, moved: false };
    clearTimeout(longPressTimer);
    if (dragActive) {
      const n = normalizedOnCanvas(ev.clientX, ev.clientY);
      sendWs({ op: "down", x: n.x, y: n.y });
    } else if (prefs.controlMode === "direct") {
      longPressTimer = setTimeout(() => {
        if (downPos && !downPos.moved && pointers.size === 1) {
          const n = normalizedOnCanvas(downPos.clientX, downPos.clientY);
          sendWs({ op: "right", x: n.x, y: n.y });
          downPos.moved = true;
        }
      }, 500);
    }
  });

  stage.addEventListener("pointermove", (ev) => {
    if (!pointers.has(ev.pointerId)) return;
    const prev = pointers.get(ev.pointerId);
    const local = stageCoords(ev.clientX, ev.clientY);
    pointers.set(ev.pointerId, { x: local.x, y: local.y, clientX: ev.clientX, clientY: ev.clientY });

    if (pointers.size === 2 && pinchState) {
      const [a, b] = Array.from(pointers.values());
      const dist = Math.hypot(b.x - a.x, b.y - a.y);
      const midX = (a.x + b.x) / 2;
      const midY = (a.y + b.y) / 2;
      const distDelta = Math.abs(dist - pinchState.startDist);
      const scrollDy = midY - pinchState.lastMidY;
      // Two-finger vertical scroll when fingers glide together without pinching apart
      if (view.scale <= 1.05 && distDelta < 18 && Math.abs(scrollDy) > 3) {
        sendWs({ op: "wheel", value: Math.round(scrollDy * 4), horizontal: false });
        pinchState.lastMidY = midY;
        return;
      }
      pinchState.lastMidY = midY;
      const next = computePinchTransform(pinchState, dist, midX, midY);
      view.scale = next.scale; view.tx = next.tx; view.ty = next.ty;
      clampView();
      return;
    }
    if (downPos) {
      const dx = local.x - prev.x;
      const dy = local.y - prev.y;
      if (Math.hypot(local.x - downPos.x, local.y - downPos.y) > 7) {
        downPos.moved = true;
        clearTimeout(longPressTimer);
      }
      if (prefs.controlMode === "trackpad" && !dragActive) {
        sendWs({ op: "relative", dx: dx * 1.6, dy: dy * 1.6 });
      } else if (view.scale > 1.05 && downPos.moved && !dragActive) {
        view.tx += dx; view.ty += dy;
        clampView();
      } else if (downPos.moved || dragActive) {
        const n = normalizedOnCanvas(ev.clientX, ev.clientY);
        sendWs({ op: "move", x: n.x, y: n.y });
      }
    }
  });

  function onPointerFinish(ev) {
    clearTimeout(longPressTimer);
    if (dragActive) {
      const n = normalizedOnCanvas(ev.clientX, ev.clientY);
      sendWs({ op: "up", x: n.x, y: n.y });
    } else if (pointers.size === 1 && downPos && !downPos.moved) {
      const now = performance.now();
      const n = normalizedOnCanvas(ev.clientX, ev.clientY);
      if (now - lastTapAt < 280) {
        sendWs({ op: "double", x: n.x, y: n.y });
        lastTapAt = 0;
      } else {
        sendWs({ op: "click", x: n.x, y: n.y });
        lastTapAt = now;
      }
    }
    pointers.delete(ev.pointerId);
    if (pointers.size < 2) pinchState = null;
    if (pointers.size === 0) downPos = null;
  }
  stage.addEventListener("pointerup", onPointerFinish);
  stage.addEventListener("pointercancel", onPointerFinish);
  stage.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    sendWs({ op: "wheel", value: ev.deltaY > 0 ? -120 : 120, horizontal: false });
  }, { passive: false });

  // System monitoring & processes
  async function pollSystem() {
    if (!paired) return;
    try {
      const res = await fetch("/v2/system", { method: "POST" });
      if (!res.ok) return;
      const d = await res.json();
      const memTxt = `${Number(d.ram_used_gb).toFixed(1)} / ${Number(d.ram_total_gb).toFixed(1)} GB`;
      const upTxt = `${d.uptime_hours ?? (d.uptime_sec / 3600).toFixed(1)} h`;
      $("homeCpu").textContent = `${d.cpu_percent}%`;
      $("homeRam").textContent = memTxt;
      $("homeGpu").textContent = d.gpu_percent != null ? `${d.gpu_percent}%` : "N/A";
      $("homeGpuTemp").textContent = d.gpu_temp_status || "No sensor exposed";

      $("sysCpu").textContent = `${d.cpu_percent}%`;
      $("sysRam").textContent = memTxt;
      $("sysDisk").textContent = `${d.disk_percent}%`;
      $("sysUptime").textContent = upTxt;
      $("sysCpuTemp").textContent = d.cpu_temp_status || "No sensor exposed";
      $("sysGpuTemp").textContent = d.gpu_temp_status || "No sensor exposed";
      $("sysGpu").textContent = d.gpu_percent != null ? `${d.gpu_percent}%` : "N/A";
      $("sysNet").textContent = `↑${d.net_tx_mbs ?? 0} ↓${d.net_rx_mbs ?? 0} MB/s`;

      if (d.power && d.power.scheduled) {
        $("cancelPowerBtn").classList.remove("hidden");
        $("powerStatus").textContent = `Scheduled: ${d.power.action} in ${d.power.remaining_sec}s`;
      } else {
        $("cancelPowerBtn").classList.add("hidden");
        $("powerStatus").textContent = "";
      }
    } catch (_) {}
  }

  async function loadProcesses() {
    try {
      const res = await fetch("/v2/processes", { method: "POST" });
      if (!res.ok) return;
      const d = await res.json();
      const box = $("procList");
      box.innerHTML = "";
      (d.processes || []).slice(0, 20).forEach((p) => {
        const row = document.createElement("div");
        row.className = "proc-row";
        row.innerHTML = `<span class="file-name">${escapeHtml(p.name)}</span><span class="mono tiny muted">PID ${p.pid} · ${p.ram_mb} MB</span>`;
        box.appendChild(row);
      });
    } catch (_) {}
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // Files & Transfers
  const transfers = new window.MyPCTransfers.TransferManager(renderTransfers, () => loadFiles(currentFolder));
  const fmtBytes = window.MyPCTransfers.formatBytes;

  function renderTransfers(jobs) {
    const box = $("transferList");
    if (!jobs.length) { box.textContent = "No active transfers."; return; }
    box.innerHTML = "";
    jobs.slice(0, 12).forEach((j) => {
      const pct = j.size > 0 ? Math.min(100, Math.round((j.done / j.size) * 100)) : j.status === "completed" ? 100 : 0;
      const speed = j.speedBps ? `${fmtBytes(j.speedBps)}/s` : "--";
      const eta = j.etaSec != null ? ` · ETA ${j.etaSec}s` : "";
      const row = document.createElement("div");
      row.className = "transfer-row";
      row.innerHTML = `
        <div class="file-meta">
          <div class="file-name">${j.direction === "upload" ? "↑" : "↓"} ${escapeHtml(j.name)}</div>
          <div class="tiny muted">${j.status} · ${pct}% (${fmtBytes(j.done)} / ${fmtBytes(j.size)}) · ${speed}${eta} ${j.error ? "· " + escapeHtml(j.error) : ""}</div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
        </div>
        <div class="file-actions"></div>`;
      const actions = row.querySelector(".file-actions");
      if (j.status === "active" || j.status === "pending" || j.status === "paused") {
        const pb = document.createElement("button");
        pb.className = "chip-btn"; pb.textContent = j.paused ? "Resume" : "Pause";
        pb.onclick = () => transfers.togglePause(j.id);
        actions.appendChild(pb);
        const cb = document.createElement("button");
        cb.className = "chip-btn"; cb.textContent = "Cancel";
        cb.onclick = () => transfers.cancel(j.id);
        actions.appendChild(cb);
      } else if (j.status === "failed") {
        const rb = document.createElement("button");
        rb.className = "chip-btn"; rb.textContent = "Retry";
        rb.onclick = () => transfers.retry(j.id);
        actions.appendChild(rb);
      }
      box.appendChild(row);
    });
  }

  async function loadFiles(folder) {
    currentFolder = folder || "";
    const search = $("fileSearch").value.trim();
    const sort = $("fileSort").value;
    const res = await fetch(`/v2/file?op=list&path=${encodeURIComponent(currentFolder)}&search=${encodeURIComponent(search)}&sort=${encodeURIComponent(sort)}`, { method: "POST" });
    if (!res.ok) return;
    const data = await res.json();
    $("breadcrumb").textContent = `${data.root_name || "Shared"} / ${currentFolder}`;
    const list = $("fileList");
    list.innerHTML = "";
    if (!data.entries.length) { list.innerHTML = `<div class="muted small">Folder is empty.</div>`; return; }

    data.entries.forEach((entry) => {
      const ext = entry.is_dir ? "folder" : (entry.name.includes(".") ? entry.name.split(".").pop().toLowerCase() : "file");
      const dt = new Date(entry.modified * 1000).toLocaleString();
      const row = document.createElement("div");
      row.className = "file-row";
      const thumbHtml = (!entry.is_dir && entry.mime.startsWith("image/"))
        ? `<img class="file-thumb" loading="lazy" src="/v2/file/preview?path=${encodeURIComponent(entry.path)}" alt="" />`
        : "";
      row.innerHTML = `
        ${thumbHtml}
        <div class="file-meta">
          <div class="file-name">${escapeHtml(entry.name)}</div>
          <div class="tiny muted">${entry.is_dir ? "Folder" : `${fmtBytes(entry.size)} · ${ext} · ${dt}`}</div>
        </div>
        <div class="file-actions"></div>`;
      const actions = row.querySelector(".file-actions");
      if (entry.is_dir) {
        const openBtn = document.createElement("button");
        openBtn.className = "chip-btn"; openBtn.textContent = "Open";
        openBtn.onclick = () => loadFiles(entry.path);
        actions.appendChild(openBtn);
      } else {
        const dlBtn = document.createElement("button");
        dlBtn.className = "chip-btn accent-soft"; dlBtn.textContent = "Receive";
        dlBtn.onclick = () => transfers.enqueueDownload(entry);
        actions.appendChild(dlBtn);
      }
      const moreBtn = document.createElement("button");
      moreBtn.className = "chip-btn"; moreBtn.textContent = "More +";
      const extraBox = document.createElement("div");
      extraBox.className = "row gap wrap hidden";
      extraBox.style.width = "100%";
      extraBox.style.marginTop = "6px";
      moreBtn.onclick = () => {
        extraBox.classList.toggle("hidden");
        moreBtn.textContent = extraBox.classList.contains("hidden") ? "More +" : "More −";
      };
      actions.appendChild(moreBtn);

      if (entry.is_dir) {
        const zipBtn = document.createElement("a");
        zipBtn.className = "chip-btn accent-soft";
        zipBtn.textContent = "Download ZIP";
        zipBtn.style.textDecoration = "none";
        zipBtn.style.color = "inherit";
        zipBtn.href = `/v2/file/zip?path=${encodeURIComponent(entry.path)}`;
        zipBtn.download = `${entry.name}.zip`;
        extraBox.appendChild(zipBtn);
      }

      if (!entry.is_dir && /^(image|video|audio|text)\//.test(entry.mime)) {
        const prevBtn = document.createElement("button");
        prevBtn.className = "chip-btn"; prevBtn.textContent = "Preview";
        prevBtn.onclick = () => openPreview(entry);
        extraBox.appendChild(prevBtn);
      }
      const renBtn = document.createElement("button");
      renBtn.className = "chip-btn"; renBtn.textContent = "Rename";
      renBtn.onclick = async () => {
        const next = prompt("New name:", entry.name);
        if (!next || next === entry.name) return;
        const r = await fetch(`/v2/file?op=rename&path=${encodeURIComponent(entry.path)}&new=${encodeURIComponent(next)}`, { method: "POST" });
        if (!r.ok) alert((await r.json()).error || "Rename failed");
        loadFiles(currentFolder);
      };
      extraBox.appendChild(renBtn);
      const delBtn = document.createElement("button");
      delBtn.className = "chip-btn"; delBtn.textContent = "Delete";
      delBtn.onclick = async () => {
        const conf = prompt(`Type "${entry.name}" to confirm delete:`);
        if (conf !== entry.name) return;
        const r = await fetch(`/v2/file?op=delete&path=${encodeURIComponent(entry.path)}&confirm=${encodeURIComponent(conf)}`, { method: "POST" });
        if (!r.ok) alert((await r.json()).error || "Delete failed");
        loadFiles(currentFolder);
      };
      extraBox.appendChild(delBtn);

      row.style.flexWrap = "wrap";
      row.appendChild(extraBox);
      list.appendChild(row);
    });
  }

  async function openPreview(entry) {
    $("previewTitle").textContent = entry.name;
    const body = $("previewBody");
    body.innerHTML = "";
    const url = `/v2/file/preview?path=${encodeURIComponent(entry.path)}`;
    if (entry.mime.startsWith("image/")) {
      const img = document.createElement("img"); img.src = url; body.appendChild(img);
    } else if (entry.mime.startsWith("video/")) {
      const vid = document.createElement("video"); vid.src = url; vid.controls = true; body.appendChild(vid);
    } else if (entry.mime.startsWith("audio/")) {
      const aud = document.createElement("audio"); aud.src = url; aud.controls = true; body.appendChild(aud);
    } else {
      const pre = document.createElement("pre");
      pre.textContent = (await (await fetch(url)).text()).slice(0, 20000);
      body.appendChild(pre);
    }
    $("previewModal").classList.remove("hidden");
  }

  // Events
  $("settingsBtn").onclick = () => showTab(currentTab === "settingsView" ? (paired ? lastNonSettingsTab : "pairView") : "settingsView");
  $("settingsBackBtn").onclick = () => showTab(paired ? lastNonSettingsTab : "pairView");
  document.querySelectorAll(".nav-btn").forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });

  document.querySelectorAll("[data-mode-pick]").forEach((el) => {
    el.onclick = () => { prefs.mode = el.dataset.modePick; savePrefs(); applyTheme(); };
  });
  document.querySelectorAll("[data-accent-pick]").forEach((el) => {
    el.onclick = () => { prefs.accent = el.dataset.accentPick; savePrefs(); applyTheme(); };
  });
  $("resolutionSelect").onchange = (e) => { prefs.resolution = e.target.value; savePrefs(); requestNextFrame(true); };
  $("presetSelect").onchange = (e) => { prefs.preset = e.target.value; savePrefs(); requestNextFrame(true); };
  $("sensorFullscreenChk").onchange = (e) => {
    prefs.sensorFullscreen = e.target.checked;
    savePrefs();
    if (native && native.setFullscreenState) native.setFullscreenState(isFullscreenActive(), prefs.sensorFullscreen, syncPcRotate);
  };
  $("syncPcRotateChk").onchange = (e) => {
    syncPcRotate = !!e.target.checked;
    prefs.syncPcRotate = syncPcRotate;
    savePrefs();
    if (!syncPcRotate) {
      requestRotate("restore");
    }
    if (native && native.setPcRotationSync) native.setPcRotationSync(syncPcRotate);
  };
  document.querySelectorAll("[data-rot]").forEach((b) => {
    b.onclick = () => {
      const target = b.dataset.rot === "restore" ? "restore" : Number(b.dataset.rot);
      requestRotate(target);
    };
  });

  $("modeToggleBtn").onclick = () => {
    prefs.controlMode = prefs.controlMode === "direct" ? "trackpad" : "direct";
    savePrefs(); applyTheme();
  };
  $("dragToggleBtn").onclick = () => {
    dragActive = !dragActive;
    applyTheme();
  };
  $("rightClickBtn").onclick = () => sendWs({ op: "right", x: 0.5, y: 0.5 });
  $("zoomPillBtn").onclick = () => { view.scale = 1; view.tx = 0; view.ty = 0; clampView(); };
  function resetFsBarTimer() {
    if (!isFullscreenActive()) return;
    $("viewportShell").classList.remove("fs-bar-hidden");
    $("fsShowBarBtn").classList.add("hidden");
    clearTimeout(fsHideTimer);
    fsHideTimer = setTimeout(() => {
      if (isFullscreenActive()) {
        $("viewportShell").classList.add("fs-bar-hidden");
        $("fsShowBarBtn").classList.remove("hidden");
      }
    }, 3000);
  }
  $("fsShowBarBtn").onclick = () => resetFsBarTimer();

  function enterFullscreenUi() {
    inCssFullscreen = true;
    $("viewportShell").classList.add("app-fs");
    $("viewportShell").classList.remove("fs-bar-hidden");
    $("fsExitBtn").classList.remove("hidden");
    $("fsShowBarBtn").classList.add("hidden");
    stage.style.aspectRatio = "auto";
    stage.style.maxHeight = "";
    if (native && native.setFullscreenState) native.setFullscreenState(true, prefs.sensorFullscreen, syncPcRotate);
    resetFsBarTimer();
    requestNextFrame(true);
  }
  function exitFullscreenUi() {
    inCssFullscreen = false;
    clearTimeout(fsHideTimer);
    $("viewportShell").classList.remove("app-fs", "fs-bar-hidden");
    $("fsExitBtn").classList.add("hidden");
    $("fsShowBarBtn").classList.add("hidden");
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    if (syncPcRotate) requestRotate("restore");
    if (canvas.width && canvas.height) applyPcAspect(canvas.width, canvas.height);
    if (native && native.setFullscreenState) native.setFullscreenState(false, prefs.sensorFullscreen, syncPcRotate);
  }
  $("fullscreenBtn").onclick = async () => {
    if (!isFullscreenActive()) {
      enterFullscreenUi();
      try {
        await $("viewportShell").requestFullscreen();
      } catch (_) {}
    } else {
      exitFullscreenUi();
    }
  };
  $("fsExitBtn").onclick = () => exitFullscreenUi();
  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement && inCssFullscreen) {
      // Keep CSS fullscreen only if user didn't explicitly exit via native back
      exitFullscreenUi();
    }
  });

  document.querySelectorAll("[data-key]").forEach((b) => { b.onclick = () => sendWs({ op: "key", value: b.dataset.key }); });
  document.querySelectorAll("[data-combo]").forEach((b) => { b.onclick = () => sendWs({ op: "combo", value: b.dataset.combo }); });
  $("sendTextBtn").onclick = () => {
    const val = $("textInput").value;
    if (!val) return;
    sendWs({ op: "text", value: val });
    $("textInput").value = "";
  };

  $("uploadPicker").onchange = (ev) => {
    Array.from(ev.target.files || []).forEach((file) => transfers.enqueueUpload(file, currentFolder));
    ev.target.value = "";
  };
  $("refreshFilesBtn").onclick = () => loadFiles(currentFolder);
  $("filesMoreBtn").onclick = () => $("filesMoreMenu").classList.toggle("hidden");
  $("upDirBtn").onclick = () => {
    if (!currentFolder) return;
    const parts = currentFolder.split("/"); parts.pop();
    loadFiles(parts.join("/"));
  };
  $("fileSearch").oninput = () => loadFiles(currentFolder);
  $("fileSort").onchange = () => loadFiles(currentFolder);
  $("newFolderBtn").onclick = async () => {
    const name = prompt("New folder name:");
    if (!name) return;
    const rel = currentFolder ? `${currentFolder}/${name}` : name;
    const r = await fetch(`/v2/file?op=mkdir&path=${encodeURIComponent(rel)}`, { method: "POST" });
    if (!r.ok) alert((await r.json()).error || "Could not create folder");
    loadFiles(currentFolder);
  };
  $("refreshProcBtn").onclick = loadProcesses;
  $("closePreviewBtn").onclick = () => $("previewModal").classList.add("hidden");
  $("disconnectBtn").onclick = () => {
    userDisconnected = true;
    clearTimeout(reconnectTimer);
    if (ws) ws.close();
    showTab("pairView");
  };

  document.querySelectorAll("[data-power]").forEach((btn) => {
    btn.onclick = async () => {
      const action = btn.dataset.power;
      if (!confirm(`Schedule PC ${action} in 30 seconds?`)) return;
      await fetch("/v2/power", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, confirm: action, delay_sec: 30 }),
      });
      pollSystem();
    };
  });
  $("cancelPowerBtn").onclick = async () => {
    await fetch("/v2/power", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "cancel", confirm: "cancel" }),
    });
    pollSystem();
  };

  $("pairSubmitBtn").onclick = async () => {
    const code = $("pairCodeInput").value.trim();
    const device_name = $("deviceNameInput").value.trim() || "Phone";
    $("pairError").textContent = "";
    const res = await fetch("/v2/pair", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, device_name }),
    });
    const data = await res.json();
    if (!res.ok) { $("pairError").textContent = data.error || "Pairing failed."; return; }
    paired = true;
    showTab("homeView");
    connectSession();
  };
  $("reconnectBtn").onclick = () => connectSession();
  $("settingsReconnectBtn").onclick = () => { showTab("homeView"); connectSession(); };
  $("unpairBtn").onclick = () => {
    if (!confirm("Revoke this device? You will need to pair again.")) return;
    sendWs({ op: "revoke" });
  };

  if (native && typeof native.openQrScanner === "function") {
    $("nativeScanBtn").classList.remove("hidden");
    $("nativeScanBtn").onclick = () => native.openQrScanner();
    $("settingsScanBtn").classList.remove("hidden");
    $("settingsScanBtn").onclick = () => native.openQrScanner();
  }

  async function bootstrap() {
    applyTheme();
    try {
      const info = await fetch("/v2/info").then((r) => r.json());
      $("tlsPinText").textContent = info.fingerprint ? `TLS SHA-256: ${info.fingerprint}` : "";
      if (info.paired) {
        paired = true;
        showTab("homeView");
        connectSession();
      } else {
        showTab("pairView");
      }
    } catch (_) {
      showTab("pairView");
    }
  }
  bootstrap();
})();
