/**
 * ESP32-CAM Cloud Relay Server — Forest & Zero-Latency Edition
 *
 * A lightweight Express server acting as an in-memory frame & wildlife-alert
 * broker. Designed to prevent the Cache Trap with aggressive no-cache headers
 * and support low-bandwidth forest deployments (10s heartbeat threshold).
 *
 * Routes:
 *   POST /upload        — Receives base64 JPEG frames + optional AI detection metadata
 *   GET  /latest-frame  — Serves the freshest frame + detections + recent alerts (NO-CACHE)
 *   GET  /detections    — Returns the latest 25 wildlife/human sightings
 *   GET  /health        — Health check endpoint
 */

const fs = require('fs');
const path = require('path');
const express = require('express');
const cors = require('cors');

const app = express();
const PORT = process.env.PORT || 3001;

// ─── Middleware ───────────────────────────────────────────────
app.use(cors());
app.use(express.json({ limit: '10mb' }));

// Serve local dashboard at http://localhost:3001 if frontend directory exists
const frontendDir = path.join(__dirname, '..', 'frontend');
if (fs.existsSync(frontendDir)) {
  app.use(express.static(frontendDir));
}

// ─── In-Memory Frame & Alert Store ───────────────────────────
let latestFrame = null;
let lastUpdateTime = 0;
let latestDetections = [];
let latestAlertLevel = 'none';
let latestMode = 'normal';
let recentAlerts = [];

// ─── Constants ───────────────────────────────────────────────
// 10 seconds allows 3–5s low-bandwidth forest heartbeats to stay online
const OFFLINE_THRESHOLD_MS = 10000;
const MAX_RECENT_ALERTS = 25;

// ─── Routes ──────────────────────────────────────────────────

/**
 * POST /upload
 * Expects JSON: { "image": "base64_jpeg", "detections"?: [...], "alertLevel"?: "...", "mode"?: "..." }
 */
app.post('/upload', (req, res) => {
  const { image, detections, alertLevel, capturedAt, mode } = req.body || {};

  if (!image) {
    return res.status(400).json({ error: 'Missing "image" field in request body' });
  }

  latestFrame = image;
  lastUpdateTime = Date.now();
  latestDetections = Array.isArray(detections) ? detections : [];
  latestAlertLevel = alertLevel || 'none';
  latestMode = mode || 'normal';

  if (latestDetections.length > 0) {
    const entry = {
      timestamp: capturedAt || new Date().toISOString(),
      alertLevel: latestAlertLevel,
      detections: latestDetections
    };
    recentAlerts.unshift(entry);
    if (recentAlerts.length > MAX_RECENT_ALERTS) {
      recentAlerts = recentAlerts.slice(0, MAX_RECENT_ALERTS);
    }
  }

  return res.status(200).json({ status: 'ok', timestamp: lastUpdateTime });
});

/**
 * GET /latest-frame
 * Returns the latest frame if received within the last 10 seconds,
 * along with current detections and recent wildlife/human alerts.
 */
app.get('/latest-frame', (req, res) => {
  res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, proxy-revalidate');
  res.setHeader('Pragma', 'no-cache');
  res.setHeader('Expires', '0');

  const elapsed = Date.now() - lastUpdateTime;

  if (latestFrame && elapsed < OFFLINE_THRESHOLD_MS) {
    return res.status(200).json({
      status: 'online',
      image: latestFrame,
      detections: latestDetections,
      alertLevel: latestAlertLevel,
      mode: latestMode,
      recentAlerts
    });
  }

  return res.status(200).json({
    status: 'offline',
    recentAlerts
  });
});

/**
 * GET /detections
 * Returns recent wildlife and human sightings.
 */
app.get('/detections', (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  res.status(200).json({ recentAlerts });
});

/**
 * GET /health
 * Health check for deployment platforms.
 */
app.get('/health', (req, res) => {
  res.setHeader('Cache-Control', 'no-store');

  res.status(200).json({
    status: 'healthy',
    uptime: process.uptime(),
    frameBuffered: latestFrame !== null,
    lastFrameAge: latestFrame ? Date.now() - lastUpdateTime : null,
    alertCount: recentAlerts.length
  });
});

// ─── Start Server ────────────────────────────────────────────
app.listen(PORT, () => {
  console.log(`\n🛰️  ESP32-CAM Relay Server (Forest & Zero-Latency Edition)`);
  console.log(`   ├─ Status:     RUNNING`);
  console.log(`   ├─ Port:       ${PORT}`);
  console.log(`   ├─ Upload:     POST /upload`);
  console.log(`   ├─ Stream:     GET  /latest-frame  (NO-CACHE enforced)`);
  console.log(`   ├─ Detections: GET  /detections`);
  console.log(`   └─ Health:     GET  /health\n`);
});
