/**
 * ESP32-CAM Forest & Security Stream Portal — Client Script v3
 * Zero-Latency & Low-Bandwidth Forest Edition
 */

// ═══════════════════════════════════════════════════════════════
// ▸ CONFIGURATION
// ═══════════════════════════════════════════════════════════════
const DEFAULT_CLOUD_URL = 'https://image-esp32-cam.onrender.com';
const LOCAL_RELAY_URL   = 'http://localhost:3001';

// Use same-origin when served directly by relay-server (localhost, LAN IP, or Cloudflare Tunnel)
// Use local relay for file://, and cloud relay for Vercel static hosting
const host = window.location.hostname;
let RELAY_URL = DEFAULT_CLOUD_URL;
if (window.location.protocol === 'file:') {
  RELAY_URL = LOCAL_RELAY_URL;
} else if (!host.endsWith('vercel.app')) {
  RELAY_URL = window.location.origin;
}
const POLL_INTERVAL_MS = 250;
// ═══════════════════════════════════════════════════════════════

// ─── DOM Elements ─────────────────────────────────────────────
const feedImage          = document.getElementById('feed-image');
const offlinePlaceholder = document.getElementById('offline-placeholder');
const streamContainer    = document.getElementById('stream-container');
const systemBadge        = document.getElementById('badge-system');
const systemBadgeText    = document.getElementById('badge-system-text');
const badgeModeText      = document.getElementById('badge-mode-text');
const recIndicator       = document.getElementById('rec-indicator');
const camLabel           = document.getElementById('cam-label');
const headerTimeText     = document.getElementById('header-time-text');
const viewportTime       = document.getElementById('viewport-time');
const viewportDate       = document.getElementById('viewport-date');
const statFrames         = document.getElementById('stat-frames');
const statStatus         = document.getElementById('stat-status');
const statLatency        = document.getElementById('stat-latency-val');
const streamFps          = document.getElementById('stream-fps');
const detectionStrip     = document.getElementById('detection-strip');
const sightingsList      = document.getElementById('sightings-list');
const sightingsCount     = document.getElementById('sightings-count');

// ─── State ────────────────────────────────────────────────────
let frameCount = 0;
let isOnline   = false;
let pollTimer  = null;
let lastAlertsDigest = '';

let fpsFrameCount = 0;
let fpsLastUpdate = performance.now();
let currentFps    = 0;

// ─── Clock ────────────────────────────────────────────────────
function updateClock() {
  const now = new Date();
  const dateStr = now.toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: '2-digit'
  });
  const timeStr = now.toLocaleTimeString('en-US', {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  });
  headerTimeText.textContent = `${dateStr} — ${timeStr}`;
  viewportTime.textContent = timeStr;
  viewportDate.textContent = now.toISOString().split('T')[0];
}

// ─── FPS Tracker ──────────────────────────────────────────────
function updateFps() {
  const now = performance.now();
  const delta = now - fpsLastUpdate;
  if (delta >= 1000) {
    currentFps = Math.round((fpsFrameCount / delta) * 1000);
    fpsFrameCount = 0;
    fpsLastUpdate = now;
    streamFps.textContent = `${currentFps} FPS`;
  }
}

// ─── Render Detections ────────────────────────────────────────
function renderLiveDetections(detections, alertLevel) {
  if (!detections || detections.length === 0) {
    detectionStrip.innerHTML = `<span class="detection-pill detection-pill--clear">🌲 Area Clear — Scanning for Wildlife & Humans</span>`;
    return;
  }

  const pills = detections.map(d => {
    const pct = Math.round((d.confidence || 0) * 100);
    const cat = d.category || 'wildlife';
    const icon = cat === 'danger' ? '⚠️' : (cat === 'person' ? '👤' : '🐾');
    return `<span class="detection-pill detection-pill--${cat}">${icon} ${d.label} (${pct}%)</span>`;
  });
  detectionStrip.innerHTML = pills.join('');
}

function renderRecentAlerts(recentAlerts) {
  if (!Array.isArray(recentAlerts)) return;
  const digest = JSON.stringify(recentAlerts.slice(0, 10));
  if (digest === lastAlertsDigest) return;
  lastAlertsDigest = digest;

  sightingsCount.textContent = `${recentAlerts.length} event${recentAlerts.length === 1 ? '' : 's'}`;

  if (recentAlerts.length === 0) {
    sightingsList.innerHTML = `<div class="sightings-empty">No animals or persons detected yet.</div>`;
    return;
  }

  const items = recentAlerts.slice(0, 10).map(entry => {
    const timeStr = (entry.timestamp || '').replace('T', ' ').slice(0, 19);
    const tags = (entry.detections || []).map(d => {
      const pct = Math.round((d.confidence || 0) * 100);
      return `<span class="sighting-tag sighting-tag--${d.category || 'wildlife'}">${d.label} ${pct}%</span>`;
    }).join(' ');
    const badgeCls = entry.alertLevel === 'danger' ? 'danger' : (entry.alertLevel === 'person' ? 'person' : 'wildlife');
    return `
      <div class="sighting-row">
        <span class="sighting-dot sighting-dot--${badgeCls}"></span>
        <span class="sighting-time">${timeStr}</span>
        <div class="sighting-tags">${tags}</div>
      </div>
    `;
  });

  sightingsList.innerHTML = items.join('');
}

// ─── Set Online State ─────────────────────────────────────────
function setOnline(data) {
  if (!isOnline) {
    isOnline = true;
    streamContainer.classList.add('online');
    streamContainer.classList.remove('offline');

    systemBadge.classList.add('badge--online');
    systemBadge.classList.remove('badge--offline');
    systemBadgeText.textContent = '● System Online (Live)';

    recIndicator.classList.remove('hidden');
    camLabel.textContent = 'ESP32-CAM • Live Feed';

    offlinePlaceholder.classList.add('hidden');
    feedImage.style.opacity = '1';
  }

  feedImage.src = 'data:image/jpeg;base64,' + data.image;
  frameCount++;
  fpsFrameCount++;

  statFrames.innerHTML = `FRAMES <span class="value green">${frameCount.toLocaleString()}</span>`;
  statStatus.innerHTML = `STATUS <span class="value green">RECEIVING</span>`;

  if (badgeModeText) {
    badgeModeText.textContent = data.mode === 'forest-low-bw' ? 'Link: Forest Low-BW' : 'Link: Standard';
  }

  renderLiveDetections(data.detections || [], data.alertLevel || 'none');
  renderRecentAlerts(data.recentAlerts || []);
  updateFps();
}

// ─── Set Offline State ────────────────────────────────────────
function setOffline(recentAlerts) {
  if (isOnline || frameCount === 0) {
    isOnline = false;
    streamContainer.classList.remove('online');
    streamContainer.classList.add('offline');

    systemBadge.classList.remove('badge--online');
    systemBadge.classList.add('badge--offline');
    systemBadgeText.textContent = 'Status: Offline';

    recIndicator.classList.add('hidden');
    camLabel.textContent = 'CAM-01 • Disconnected';

    offlinePlaceholder.classList.remove('hidden');
    feedImage.style.opacity = '0';

    statStatus.innerHTML = `STATUS <span class="value red">NO SIGNAL</span>`;
    streamFps.textContent = '-- FPS';
    statLatency.textContent = '--';
    statLatency.className = 'value';
    detectionStrip.innerHTML = `<span class="detection-pill detection-pill--clear">Waiting for ESP32-CAM stream…</span>`;

    fpsFrameCount = 0;
    currentFps = 0;
  }

  if (recentAlerts) {
    renderRecentAlerts(recentAlerts);
  }
}

// ─── Poll Relay Server (Zero-Cache) ──────────────────────────
async function pollFrame() {
  const fetchStart = performance.now();

  try {
    const cacheBuster = Date.now();
    const response = await fetch(`${RELAY_URL}/latest-frame?t=${cacheBuster}`, {
      cache: 'no-store',
      headers: {
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache'
      }
    });

    if (!response.ok) {
      setOffline();
      return;
    }

    const data = await response.json();

    const latencyMs = Math.round(performance.now() - fetchStart);
    if (latencyMs < 200) {
      statLatency.textContent = `${latencyMs}ms`;
      statLatency.className = 'value green';
    } else if (latencyMs < 500) {
      statLatency.textContent = `${latencyMs}ms`;
      statLatency.className = 'value cyan';
    } else {
      statLatency.textContent = `${latencyMs}ms`;
      statLatency.className = 'value red';
    }

    if (data.status === 'online' && data.image) {
      setOnline(data);
    } else {
      setOffline(data.recentAlerts);
    }
  } catch (err) {
    setOffline();
  }
}

// ─── Initialize ───────────────────────────────────────────────
function init() {
  updateClock();
  setInterval(updateClock, 1000);
  setOffline();
  pollTimer = setInterval(pollFrame, POLL_INTERVAL_MS);
}

document.addEventListener('DOMContentLoaded', init);
