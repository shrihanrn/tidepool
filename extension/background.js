// SPEC.md §7: the extension is a sensor and an actuator, never a decision
// maker. All it does here is report focus events to the native host and
// relay whatever plan comes back -- there's no grouping/scoring logic in
// this file, on purpose.
//
// Framing note: chrome.runtime.connectNative handles the native messaging
// length-prefixing for us on this side -- we just post plain JS objects.
// The native host (app/src-tauri/src/bin/native_host.rs) is the side that
// has to implement Chrome's actual wire format by hand.

const HOST_NAME = "com.tidepool.bridge";

let port = null;
let currentTabId = null;
let focusStartedAt = null;

function connect() {
  port = chrome.runtime.connectNative(HOST_NAME);
  port.onMessage.addListener((message) => {
    console.log("tidepool: native host says", message);
  });
  port.onDisconnect.addListener(() => {
    if (chrome.runtime.lastError) {
      console.warn("tidepool: native host disconnected:", chrome.runtime.lastError.message);
    }
    port = null;
  });
  return port;
}

function send(message) {
  if (!port) connect();
  try {
    port.postMessage(message);
  } catch (e) {
    console.warn("tidepool: failed to send, will reconnect on next event:", e);
    port = null;
  }
}

// Ends the focus period for whatever tab was previously active and
// reports it as one focus event with the actual dwell time -- SPEC.md
// §5.3 reinforcement is weighted by how long the user actually stayed,
// so duration has to be measured here, not guessed later.
function flushCurrentFocus() {
  if (currentTabId === null || focusStartedAt === null) return;

  const durationMs = Date.now() - focusStartedAt;
  const tabId = currentTabId;
  currentTabId = null;
  focusStartedAt = null;

  chrome.tabs.get(tabId, (tab) => {
    if (chrome.runtime.lastError || !tab || !tab.url) return;
    send({
      type: "event",
      kind: "focus",
      target: {
        kind: "tab",
        url: tab.url,
        title: tab.title || tab.url,
        pinned: !!tab.pinned,
      },
      ts: focusStartedAt,
      duration_ms: durationMs,
    });
  });
}

function startTrackingFocus(tabId) {
  currentTabId = tabId;
  focusStartedAt = Date.now();
}

chrome.runtime.onInstalled.addListener(() => {
  console.log("Tidepool extension installed");
});

chrome.tabs.onActivated.addListener(({ tabId }) => {
  flushCurrentFocus();
  startTrackingFocus(tabId);
});

chrome.windows.onFocusChanged.addListener((windowId) => {
  if (windowId === chrome.windows.WINDOW_ID_NONE) {
    // Focus left the browser entirely (e.g. switched to another app).
    flushCurrentFocus();
    return;
  }
  chrome.tabs.query({ active: true, windowId }, ([tab]) => {
    if (!tab) return;
    flushCurrentFocus();
    startTrackingFocus(tab.id);
  });
});

// Note: MV3 service workers can be unloaded after ~30s idle, which drops
// in-memory focusStartedAt state. Acceptable for the step-1 skeleton --
// revisit with chrome.storage.session if focus tracking needs to survive
// worker restarts before this ships for real.
