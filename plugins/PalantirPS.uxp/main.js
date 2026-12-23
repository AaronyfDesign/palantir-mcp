/**
 * PalantirPS.uxp panel & startup entrypoint inside Adobe Photoshop (UXP API v2).
 */

"use strict";

const photoshop = require("photoshop");
const uxp = require("uxp");
const { createPSHandlers } = require("./psHandlers.js");
const { PSBridgePollClient } = require("./bridgeClient.js");

const { app, core, action, constants } = photoshop;
const localFileSystem = uxp.storage.localFileSystem;
const storageFormats = uxp.storage.formats;

const handlers = createPSHandlers({ app, core, action, constants, localFileSystem, storageFormats });
let client = null;
const logEntries = [];

function getEl(id) {
  return typeof document !== "undefined" && document ? document.getElementById(id) : null;
}

function appendLog(line) {
  console.log("[PalantirPS]", line);
  const ts = new Date().toLocaleTimeString();
  logEntries.unshift(`[${ts}] ${line}`);
  if (logEntries.length > 25) logEntries.pop();
  const eventLogEl = getEl("eventLog");
  if (eventLogEl) {
    eventLogEl.innerHTML = logEntries
      .map((item) => `<div class="log-item">${item.replace(/</g, "&lt;")}</div>`)
      .join("");
  }
}

function refreshDocSummary() {
  const docSummaryEl = getEl("docSummary");
  if (!docSummaryEl) return;
  try {
    const doc = app.activeDocument;
    if (!doc) {
      docSummaryEl.textContent = "无打开文档";
      return;
    }
    docSummaryEl.textContent = `${doc.title || doc.name} (${doc.width}x${doc.height}, ${doc.layers.length} 顶层图层)`;
  } catch (_err) {
    docSummaryEl.textContent = "无法读取活动文档";
  }
}

function renderStatus(st) {
  if (st.error) {
    console.error("[PalantirPS] bridge error:", st.error);
  }
  const statusBadge = getEl("statusBadge");
  const epochInfoEl = getEl("epochInfo");
  if (statusBadge) {
    statusBadge.className = "badge";
    if (st.state === "online") {
      statusBadge.classList.add("online");
      statusBadge.textContent = "已连接";
    } else if (st.state === "offline") {
      statusBadge.classList.add("offline");
      statusBadge.textContent = "等待 Bridge";
    } else if (st.state === "connecting") {
      statusBadge.textContent = "连接中...";
    } else {
      statusBadge.textContent = "已停止";
    }
  }
  if (epochInfoEl && st.serverEpoch) {
    epochInfoEl.textContent = `Epoch: ${st.serverEpoch}`;
  }
  refreshDocSummary();
}

function detectPlatform() {
  try {
    if (uxp.versions && uxp.versions.uxp) {
      return `${(typeof navigator !== "undefined" && navigator.platform) || "uxp"} (UXP ${uxp.versions.uxp})`;
    }
  } catch (_ignore) {
    // Fallback below.
  }
  return (typeof navigator !== "undefined" && navigator.platform) || "unknown";
}

function startBridge() {
  if (client && client.running) return;
  const bridgeUrlInput = getEl("bridgeUrl");
  const toggleBtn = getEl("toggleBtn");
  const url = ((bridgeUrlInput && bridgeUrlInput.value) || "http://127.0.0.1:8770").trim();
  const meta = {
    ps_version: (uxp.host && uxp.host.version) || "unknown",
    platform: detectPlatform(),
  };
  client = new PSBridgePollClient({
    baseUrl: url,
    meta,
    dispatch: (job) => handlers.dispatch(job),
    onStatus: renderStatus,
    onEvent: (ev) => {
      if (ev.type === "completed") {
        appendLog(`${ev.action} (${ev.request_id}) -> ${ev.ok ? "OK" : ev.code || "ERR"}`);
        refreshDocSummary();
      } else if (ev.type === "ack_error") {
        appendLog(`ACK失败 ${ev.action} HTTP ${ev.status}`);
      }
    },
  });
  client.start();
  if (toggleBtn) toggleBtn.textContent = "断开";
  appendLog(`启动轮询 ${url}`);
}

async function stopBridge() {
  const toggleBtn = getEl("toggleBtn");
  if (client) {
    await client.stop();
    client = null;
  }
  if (toggleBtn) toggleBtn.textContent = "连接";
  appendLog("已停止轮询");
}

const toggleBtn = getEl("toggleBtn");
if (toggleBtn) {
  toggleBtn.addEventListener("click", async () => {
    if (client && client.running) {
      await stopBridge();
    } else {
      startBridge();
    }
  });
}

try {
  if (uxp.entrypoints && typeof uxp.entrypoints.setup === "function") {
    uxp.entrypoints.setup({
      plugin: {
        create() {
          startBridge();
        },
        destroy() {
          stopBridge();
        },
      },
      panels: {
        palantirPsPanel: {
          show() {
            refreshDocSummary();
            startBridge();
          },
        },
      },
    });
  }
} catch (err) {
  console.error("[PalantirPS] entrypoints.setup error:", err);
}

startBridge();
