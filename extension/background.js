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

// Below this, a focus period is almost certainly pass-through noise (tab
// cycling, a new tab opened and immediately navigated away from) rather
// than real attention. Without this floor, every blip gets logged as a
// full "visit" and inflates SPEC.md §5.3 reinforcement scoring for
// whatever happened to be glanced at. Untuned -- a starting point, not a
// measured threshold.
const MIN_FOCUS_DURATION_MS = 750;

// Only track real webpages. chrome://, chrome-extension://, about:, and
// devtools:// pages are browser UI, not user content -- tracking them
// pollutes the co-occurrence graph and would show "New Tab" as a
// standing entry in Now/You.
const TRACKABLE_URL_PATTERN = /^https?:\/\//i;

let port = null;
let currentTabId = null;
let focusStartedAt = null;

// tabId -> target_id, learned from acks. Lets a close event (SPEC.md §7)
// reference a target by id, matching the spec's own close example,
// instead of re-resolving/re-hashing the tab's info a second time.
const tabTargetIds = new Map();

// FIFO of tabIds whose focus event is awaiting an ack. Safe without an
// explicit correlation id because native_host.rs processes exactly one
// message at a time in a strict read-handle-write loop, and a native
// messaging port preserves message order -- so acks arrive in the same
// order their events were sent.
const pendingAckTabIds = [];

function connect() {
  port = chrome.runtime.connectNative(HOST_NAME);
  port.onMessage.addListener((message) => {
    if (message && message.type === "ack" && message.target_id) {
      const tabId = pendingAckTabIds.shift();
      if (tabId !== undefined) {
        tabTargetIds.set(tabId, message.target_id);
      }
      return;
    }
    console.log("tidepool: native host says", message);
  });
  port.onDisconnect.addListener(() => {
    if (chrome.runtime.lastError) {
      console.warn("tidepool: native host disconnected:", chrome.runtime.lastError.message);
    }
    port = null;
  });
  // Tier 0 bootstrap (SPEC.md §5.1): every fresh connection re-syncs
  // whatever the user has already organized in Chrome, before any
  // behavioral data exists. Tied to connection lifetime rather than a
  // separate timer/listener -- a new connection (fresh install, browser
  // restart, or a service worker restart reconnecting) is exactly the
  // moment "what does Chrome's tab group state actually look like right
  // now" is worth re-checking.
  syncExistingGroups();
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

// Tier 0 bootstrap: reads Chrome's *existing* tab groups -- name, color,
// tab order, membership -- and reports them as a single sync_groups
// message. This is the "know what the user already organized, with zero
// behavioral history" mechanism discussed for the product: the user
// already told Chrome what they want by making these groups themselves,
// so there's nothing to infer, only to read.
//
// Best-effort, not universal: a group's on-screen position isn't a
// direct Chrome API field, so it's approximated as the lowest tab index
// among the group's own (trackable) member tabs -- correct for the
// common case of contiguous, non-interleaved groups, not guaranteed
// for every possible arrangement.
async function syncExistingGroups() {
  try {
    const groups = await chrome.tabGroups.query({});
    if (groups.length === 0) return;

    const allTabs = await chrome.tabs.query({});
    const payload = [];

    for (const group of groups) {
      const memberTabs = allTabs
        .filter((t) => t.groupId === group.id && t.url && TRACKABLE_URL_PATTERN.test(t.url))
        .sort((a, b) => a.index - b.index);
      if (memberTabs.length === 0) continue;

      payload.push({
        name: group.title || "",
        color: group.color,
        position: Math.min(...memberTabs.map((t) => t.index)),
        tabs: memberTabs.map((t) => ({
          kind: "tab",
          url: t.url,
          title: t.title || t.url,
          pinned: !!t.pinned,
        })),
      });
    }

    if (payload.length > 0) {
      send({ type: "sync_groups", groups: payload });
    }
  } catch (e) {
    console.warn("tidepool: failed to sync existing groups:", e);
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
  // Captured locally -- startTrackingFocus() runs synchronously right
  // after this function returns (see the onActivated listener below),
  // so by the time chrome.tabs.get's callback fires, the module-level
  // focusStartedAt has already been overwritten with the *next* tab's
  // start time. Reading it there instead of this local would silently
  // log the wrong timestamp for the period being reported.
  const startedAt = focusStartedAt;
  currentTabId = null;
  focusStartedAt = null;

  if (durationMs < MIN_FOCUS_DURATION_MS) return;

  chrome.tabs.get(tabId, (tab) => {
    if (chrome.runtime.lastError || !tab || !tab.url) return;
    if (!TRACKABLE_URL_PATTERN.test(tab.url)) return;
    pendingAckTabIds.push(tabId);
    send({
      type: "event",
      kind: "focus",
      target: {
        kind: "tab",
        url: tab.url,
        title: tab.title || tab.url,
        pinned: !!tab.pinned,
      },
      ts: startedAt,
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
  // Explicit trigger for the guaranteed "day one, zero activity" moment
  // -- connect() would also sync on the first lazy connection anyway
  // (e.g. the first focus event), but that could be seconds or minutes
  // away. This makes it happen immediately on install instead.
  connect();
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

// SPEC.md §7's close example references a target purely by target_id,
// which we only have once a focus event on that tab has cleared
// MIN_FOCUS_DURATION_MS and come back acked (see tabTargetIds above). A
// tab closed before that point was never reported in the first place, so
// there's nothing to close out -- skip it rather than sending a close
// for a target_id we don't have.
//
// Deliberately not attempting to flush a final partial focus period
// here: chrome.tabs.get on a tab mid-removal is unreliable (the tab may
// already be gone by the time the callback runs), so the last fraction
// of a second of dwell time on a closed tab is simply not logged, rather
// than guessed at.
chrome.tabs.onRemoved.addListener((tabId) => {
  if (currentTabId === tabId) {
    currentTabId = null;
    focusStartedAt = null;
  }

  const targetId = tabTargetIds.get(tabId);
  tabTargetIds.delete(tabId);
  if (!targetId) return;

  send({
    type: "event",
    kind: "close",
    target_id: targetId,
    ts: Date.now(),
  });
});

// "Reopen" (one of the events.kind values in SPEC.md §4.1, used by the
// §8.2 bookmark-offer trigger) is intentionally not sent as a raw event
// here. Reliably detecting "this tab is specifically a *reopen*" -- as
// opposed to just visiting a URL that happens to match one seen before
// -- isn't a single browser signal in the moment; it's a pattern over
// repeated focus events on the same target (high count, irregular
// spacing, per §8.2). That's engine scoring logic that reads the
// existing focus-event history, not something this sensor should try to
// assert live.

// Note: MV3 service workers can be unloaded after ~30s idle, which drops
// in-memory focusStartedAt/tabTargetIds/pendingAckTabIds state.
// Acceptable for this stage -- revisit with chrome.storage.session if
// this needs to survive worker restarts before it ships for real.
