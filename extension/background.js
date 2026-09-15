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

// SPEC.md §5.1 Tier 2 v1 scope: real embeddings-based content analysis
// (engine/tidepool_engine/embeddings.py). A cap on how much extracted page
// text ever leaves this machine per event -- bounds message size and, since
// raw page text is real page content (more sensitive than anything else
// this extension already sends), keeps exposure bounded even before the
// engine's own "never stored durably past the next embeddings pass"
// handling takes over. Starting guess, not a measured value.
const MAX_PAGE_TEXT_CHARS = 4000;

let port = null;
let currentTabId = null;
let focusStartedAt = null;

// tabId -> target_id, learned from acks. Lets a close event (SPEC.md §7)
// reference a target by id, matching the spec's own close example,
// instead of re-resolving/re-hashing the tab's info a second time.
const tabTargetIds = new Map();

// Chrome's tab-group id is session-local and ephemeral (doesn't survive a
// browser restart) -- the engine's own group_id is the durable one. These
// two maps are the extension's only way to translate between them, and
// they're populated *exclusively* from real organize_plan responses
// (see executeOrganizePlan below), which is the one message shape that
// ever hands both ids for the same group at once. There is no other
// source for this mapping -- sync_groups's ack (see handle_sync_groups)
// deliberately doesn't return ids, so a group the extension has only
// ever synced (never organized) has no known engine group_id yet. See
// the correction-trigger listeners below for the concrete consequence.
const engineGroupIdByChromeGroupId = new Map();
const chromeGroupIdByEngineGroupId = new Map();

// Last-known {title, color} per Chrome group id, so chrome.tabGroups
// .onUpdated (which fires on *any* property change, not just the one
// that actually changed) can tell a real recolor apart from a rename or
// a collapse/expand -- only a recolor has a corresponding correction
// kind (rules.py has no "renamed_group" action at all).
const lastKnownGroupProps = new Map();

// Tab/group ids whose *next* Chrome event is expected to be caused by
// this extension's own organize_plan execution, not a real user action.
// Without this, calling chrome.tabs.group()/chrome.tabGroups.update() to
// execute a plan would fire the exact same onUpdated/onMoved events a
// manual drag does, and the correction-trigger listeners below would
// dutifully report the engine's own decision back to itself as if the
// user had just overridden it -- corrupting Tier 0/domain-rule state
// with phantom "corrections." Each entry is consumed (deleted) the first
// time the matching event arrives, so exactly one self-caused event is
// swallowed per action, never more.
const suppressGroupChangeForTabIds = new Set();
const suppressGroupEventForGroupIds = new Set();

// FIFO of outstanding target_id-bearing acks, in send order. Safe without
// an explicit correlation id because native_host.rs processes exactly one
// message at a time in a strict read-handle-write loop, and a native
// messaging port preserves message order -- so acks arrive in the same
// order their events were sent.
//
// Both `focus` and `close` events get a target_id back in their ack
// (bridge.py's handle_event returns one for every event kind, not just
// focus) -- both must be queued here, or a close event's ack can be
// mistaken for the next still-outstanding focus event's ack. Found during
// a full review pass: the previous version of this queue only ever pushed
// focus sends, so a close event interleaved between two focus sends would
// have its ack silently steal the next focus send's queue slot --
// misattributing that close's target_id to an unrelated tab and dropping
// the real one, corrupting tabTargetIds for whatever tab lost its mapping.
// Each entry is {kind: "focus", tabId} (learn tabId -> target_id) or
// {kind: "close"} (target_id already known, nothing to learn).
const pendingTargetAcks = [];

function connect() {
  port = chrome.runtime.connectNative(HOST_NAME);
  port.onMessage.addListener((message) => {
    if (message && message.type === "ack" && message.target_id) {
      const pending = pendingTargetAcks.shift();
      if (pending && pending.kind === "focus") {
        tabTargetIds.set(pending.tabId, message.target_id);
      }
      return;
    }
    if (message && message.type === "organize_plan") {
      executeOrganizePlan(message).catch((e) => console.warn("tidepool: organize_plan execution failed:", e));
      return;
    }
    if (message && message.type === "session_restore_plan") {
      executeSessionRestore(message).catch((e) => console.warn("tidepool: session restore failed:", e));
      return;
    }
    if (message && message.type === "session_window") {
      // The delayed half of executeSessionDelete's fallback lookup --
      // see request_session_window above.
      if (message.window_id != null) {
        closeSessionWindow(message.session_id, Number(message.window_id)).catch((e) =>
          console.warn("tidepool: closing session window failed:", e)
        );
      } else {
        console.warn(
          `tidepool: delete requested for session ${message.session_id}, but no window has ever been ` +
            "recorded for it (never restored, or restored before this feature existed) -- nothing to close."
        );
      }
      return;
    }
    if (message && message.type === "session_commands") {
      for (const command of message.commands || []) {
        if (command.action === "restore") {
          send({ type: "request_session_restore", session_id: command.session_id });
        } else if (command.action === "delete") {
          executeSessionDelete(command.session_id).catch((e) =>
            console.warn("tidepool: session delete failed:", e)
          );
        }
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

// ============================================================================
// Actions: executing what the engine decides (SPEC.md §5.4/§10). Per this
// project's "engine decides, client executes" principle, none of the
// functions below make any placement/naming/ordering decisions of their
// own -- they only ever translate an already-decided plan into the
// concrete Chrome API calls that realize it. Nothing here triggers a
// request_organize/request_session_restore itself -- that's a caller's
// job (currently nothing in the codebase does, on either the extension or
// the Tauri app side; see CLAUDE.md) -- these only react once such a
// plan/response actually arrives over the port.
// ============================================================================

// target_id -> tabId, the reverse of tabTargetIds. Built fresh on every
// use rather than maintained incrementally -- these actions run
// infrequently (an organize/restore response, not a per-event hot path),
// so there's no reason to carry the bookkeeping cost of keeping a second
// map in sync on every ack.
function tabIdForTarget(targetId) {
  for (const [tabId, tid] of tabTargetIds) {
    if (tid === targetId) return tabId;
  }
  return undefined;
}

// Reconciles Chrome's live tab-group state with an `organize_plan`
// response: creates/updates groups to match `plan.groups`, then ungroups
// anything the plan no longer accounts for, then applies group order.
// Three passes, in this order, because each depends on the previous
// having already settled:
//
// 1. Membership + naming/color, per group.
// 2. Ungrouping -- anything currently grouped whose target_id isn't in
//    *any* group in the plan anymore. `organize.py`'s `evictions` field
//    only covers relocations (target moved to a *different* group,
//    already fully expressed by pass 1 grouping it there); a target the
//    engine ungrouped entirely (`refiled`/`quick_lookup`) isn't in
//    `evictions` or in any group's target_ids, so this pass is the only
//    way that drop gets reflected in Chrome at all.
// 3. Ordering -- only meaningful once membership from passes 1-2 has
//    fully settled.
//
// Known, structural limitation: only targets this session already knows
// a tabId for (i.e. present in `tabTargetIds`, learned from a focus-event
// ack -- see the module doc comment on that map) can be acted on at all.
// A target from a still-open tab this service worker instance hasn't
// seen focused yet (right after a service-worker restart, per the
// MV3-unload note at the bottom of this file) is silently skipped rather
// than guessed at, same "only act on what's actually known" principle
// `flushCurrentFocus`/`onRemoved` already apply elsewhere in this file.
async function executeOrganizePlan(plan) {
  const existingGroups = await chrome.tabGroups.query({});
  const chromeGroupIdByName = new Map(existingGroups.map((g) => [g.title || "", g.id]));

  const allPlannedTargetIds = new Set();
  for (const group of plan.groups) {
    for (const targetId of group.target_ids) allPlannedTargetIds.add(targetId);
  }

  // Pass 1: membership + naming/color.
  for (const group of plan.groups) {
    const tabIds = group.target_ids.map(tabIdForTarget).filter((id) => id !== undefined);

    // An empty (or fully-unresolvable) group has nothing to create or
    // update -- and nothing *to* update, since Chrome has no concept of
    // an empty tab group at all (the last tab leaving one removes it
    // automatically). This is also, from the execution side, the natural
    // resolution of the "should an emptied group be deleted" open
    // question CLAUDE.md flags: there is no Chrome-side group left to
    // delete once membership hits zero, regardless of what the engine's
    // own `groups` row still says.
    if (tabIds.length === 0) continue;

    let chromeGroupId = chromeGroupIdByName.get(group.name);
    tabIds.forEach((id) => suppressGroupChangeForTabIds.add(id));
    if (chromeGroupId !== undefined) {
      await chrome.tabs.group({ tabIds, groupId: chromeGroupId });
    } else {
      chromeGroupId = await chrome.tabs.group({ tabIds });
    }

    suppressGroupEventForGroupIds.add(chromeGroupId);
    await chrome.tabGroups.update(chromeGroupId, { title: group.name, color: group.color });
    lastKnownGroupProps.set(chromeGroupId, { title: group.name, color: group.color });

    engineGroupIdByChromeGroupId.set(chromeGroupId, group.id);
    chromeGroupIdByEngineGroupId.set(group.id, chromeGroupId);
  }

  // Pass 2: ungroup anything the plan dropped entirely.
  const liveTabs = await chrome.tabs.query({});
  const liveTabById = new Map(liveTabs.map((t) => [t.id, t]));
  for (const [tabId, targetId] of tabTargetIds) {
    if (allPlannedTargetIds.has(targetId)) continue;
    const tab = liveTabById.get(tabId);
    if (!tab || tab.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) continue;
    suppressGroupChangeForTabIds.add(tabId);
    await chrome.tabs.ungroup(tabId);
  }

  // Pass 3: order groups left-to-right by ascending `position`, moving
  // each to the end of the window in that order -- moving group N to the
  // end after groups 0..N-1 are already placed necessarily leaves them
  // in the right relative order without needing to compute an exact tab
  // index up front. Single-window only for now (no multi-window layout
  // concept exists anywhere in this plan's shape yet); a group this
  // session has no known Chrome id for (skipped in pass 1, or from
  // before this service worker instance existed) is left wherever it is.
  const orderedGroups = [...plan.groups].sort((a, b) => a.position - b.position);
  for (const group of orderedGroups) {
    const chromeGroupId = chromeGroupIdByEngineGroupId.get(group.id);
    if (chromeGroupId === undefined) continue;
    suppressGroupEventForGroupIds.add(chromeGroupId);
    await chrome.tabGroups.move(chromeGroupId, { index: -1 });
  }
}

// Session-tab restore (SPEC.md §10): reopens each tab from a
// `session_restore_plan`. `plan.apps` (relaunching applications) is
// handled entirely separately, on the Tauri app side
// (`relaunch_app_by_bundle_id` in `app_sensor_macos.rs`/Saarang's
// Windows equivalent) -- there is no channel today for this extension
// and the Tauri app to coordinate on one shared restore action (both
// only ever talk to the engine, never to each other), so this only ever
// covers its own half of the plan.
//
// Known, structural limitation, not an extension-side bug: `plan.tabs`
// entries carry `domain`, never a full URL -- `targets.url_hash` is the
// only thing the schema stores for a tab's address (see
// `engine/tidepool_engine/db.py`), by design, not an oversight this code
// can work around. Restoring to `https://<domain>` is the best available
// approximation with today's data -- it reopens the right site, not
// necessarily the exact original page/path. Worth flagging to whoever
// owns the schema if higher-fidelity restore ends up mattering; storing
// a real URL alongside the hash is a schema/privacy tradeoff this file
// has no business deciding on its own.
async function executeSessionRestore(plan) {
  // Already open from an earlier restore this session (or a prior run
  // whose window_id the engine still remembers, see sessions.py's
  // record_session_window) -- focus it instead of opening a second,
  // duplicate cluster window for the same session.
  if (plan.window_id) {
    try {
      await chrome.windows.update(Number(plan.window_id), { focused: true });
      sessionWindowIds.set(plan.session_id, Number(plan.window_id));
      return;
    } catch (e) {
      // Window's gone (closed by hand, or a stale id from a previous
      // browser run -- Chrome window ids don't survive a restart) --
      // fall through and open a fresh one below.
    }
  }

  const urls = (plan.tabs || []).filter((t) => t.domain).map((t) => `https://${t.domain}`);
  if (urls.length === 0) return;

  // The "cluster" this session's tabs live in isn't a Chrome tab group --
  // it's this whole dedicated window, kept separate from whatever else
  // the user has open elsewhere. The Tidepool overlay is what represents
  // it as a single clickable card; Chrome itself never sees anything
  // fancier than "a window with these tabs in it."
  const created = await chrome.windows.create({ url: urls, focused: true });
  if (created?.id != null) {
    sessionWindowIds.set(plan.session_id, created.id);
    send({ type: "record_session_window", session_id: plan.session_id, window_id: created.id });
  }
}

// In-memory fast path for delete: covers the common case (the same
// extension instance that restored a session is still running when the
// user deletes it) without a network round trip. The engine's own
// sessions.window_id column is the durable fallback for when this map
// has been lost to a service-worker restart -- see
// request_session_window below, which is a deliberately distinct
// response type from session_restore_plan so looking up a window to
// close it can never be mistaken for a request to open one.
const sessionWindowIds = new Map();

async function closeSessionWindow(sessionId, windowId) {
  try {
    await chrome.windows.remove(windowId);
  } catch (e) {
    // Already closed by hand -- nothing left to do.
  }
  sessionWindowIds.delete(sessionId);
}

async function executeSessionDelete(sessionId) {
  const windowId = sessionWindowIds.get(sessionId);
  if (windowId != null) {
    await closeSessionWindow(sessionId, windowId);
    return;
  }
  // Not known locally (service worker restarted since this session was
  // last restored here) -- ask the engine for its persisted window_id.
  // The response arrives asynchronously as a "session_window" message,
  // handled in connect()'s listener below.
  send({ type: "request_session_window", session_id: sessionId });
}

// SPEC.md §5.1 Tier 2 v1 scope: real embeddings-based content analysis.
// Extracts the focused tab's visible text for the engine to embed
// (engine/tidepool_engine/embeddings.py) -- only ever called for a tab that
// already cleared MIN_FOCUS_DURATION_MS (see flushCurrentFocus below), same
// "don't do this on every fleeting glance" gating the rest of this file
// already applies to sending a focus event at all.
//
// Fails soft, always: chrome://, extension pages, the PDF viewer, and any
// site that blocks script injection all reject executeScript -- caught here
// and turned into `null` rather than thrown, so a page this can't read
// simply falls back to the engine's existing title/domain content signal
// instead of blocking or erroring the whole focus event.
async function extractPageText(tabId) {
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId },
      func: () => document.body?.innerText ?? "",
    });
    if (!result) return null;
    return result.slice(0, MAX_PAGE_TEXT_CHARS);
  } catch (e) {
    return null;
  }
}

// Ends the focus period for whatever tab was previously active and
// reports it as one focus event with the actual dwell time -- SPEC.md
// §5.3 reinforcement is weighted by how long the user actually stayed,
// so duration has to be measured here, not guessed later.
async function flushCurrentFocus() {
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

  chrome.tabs.get(tabId, async (tab) => {
    if (chrome.runtime.lastError || !tab || !tab.url) return;
    if (!TRACKABLE_URL_PATTERN.test(tab.url)) return;

    // Awaited before send() rather than fired off separately -- keeps
    // page_text as just another field on the one focus event this tab
    // already sends, with no new message/ack correlation needed. This
    // adds extraction latency before the send, but never reorders sends
    // relative to each other, so pendingTargetAcks' ordering guarantee
    // (fixed earlier this session) is unaffected.
    const pageText = await extractPageText(tabId);

    pendingTargetAcks.push({ kind: "focus", tabId });
    const target = {
      kind: "tab",
      url: tab.url,
      title: tab.title || tab.url,
      pinned: !!tab.pinned,
    };
    if (pageText) target.page_text = pageText;
    send({
      type: "event",
      kind: "focus",
      target,
      ts: startedAt,
      duration_ms: durationMs,
    });
  });
}

function startTrackingFocus(tabId) {
  currentTabId = tabId;
  focusStartedAt = Date.now();
}

// The overlay/Tauri app queues a restore/delete session_command
// (engine's session_commands table) but has no direct channel to this
// extension -- same "no real engine-push onto an open connection"
// architecture gap notification delivery already works around by
// polling (see observations.py's Current status entry in CLAUDE.md).
// chrome.alarms, not setInterval: an MV3 service worker gets killed
// when idle and setInterval dies with it, where an alarm wakes the
// worker back up on schedule.
const SESSION_COMMAND_POLL_ALARM = "tidepool-session-command-poll";
const SESSION_COMMAND_POLL_MINUTES = 1;

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === SESSION_COMMAND_POLL_ALARM) {
    send({ type: "poll_session_commands" });
  }
});

chrome.runtime.onInstalled.addListener(() => {
  console.log("Tidepool extension installed");
  // Explicit trigger for the guaranteed "day one, zero activity" moment
  // -- connect() would also sync on the first lazy connection anyway
  // (e.g. the first focus event), but that could be seconds or minutes
  // away. This makes it happen immediately on install instead.
  connect();
  chrome.alarms.create(SESSION_COMMAND_POLL_ALARM, { periodInMinutes: SESSION_COMMAND_POLL_MINUTES });
});

// alarms created via chrome.alarms.create persist across browser
// restarts on their own, but not across an extension *update* (a fresh
// install of a new version starts with no alarms) -- re-create on
// startup too so a version bump doesn't silently stop polling until the
// next reinstall.
chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create(SESSION_COMMAND_POLL_ALARM, { periodInMinutes: SESSION_COMMAND_POLL_MINUTES });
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

  pendingTargetAcks.push({ kind: "close" });
  send({
    type: "event",
    kind: "close",
    target_id: targetId,
    ts: Date.now(),
  });
});

// Correction triggers (SPEC.md §5.1's "corrections become durable
// rules," `rules.py` engine-side): the user manually overriding grouping,
// color, or order in Chrome is exactly the "correction" signal
// `rules.record_correction` already knows how to persist -- moved_tab,
// recolored_group, reordered_group. All three are real, tested
// engine-side; before this, nothing ever sent one.
//
// `set_closure_preference` (the fourth correction kind
// `rules.record_correction` handles) has no listener here and can't: it
// isn't a Chrome tab/group event at all, it's a user expressing "always
// suggest" / "always protect" for a domain from a rundown UI action --
// and no rundown UI exists yet (CLAUDE.md already documents this exact
// gap on the engine side: "there's no rundown UI to express the
// preference from"). Not something to fake a stand-in UI for here.
//
// **The shared limitation across all three listeners below**: every one
// of moved_tab/recolored_group/reordered_group needs the engine's own
// group_id, which this extension only ever learns from a real
// organize_plan response (see `engineGroupIdByChromeGroupId` above) --
// sync_groups's ack doesn't return ids, so a group this session has only
// synced but never organized has no known engine group_id yet, and a
// correction on it is skipped with a console warning rather than sent
// with a guessed/missing id. In practice this resolves itself once
// `executeOrganizePlan` has run at least once this session.

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.groupId === undefined) return;

  if (suppressGroupChangeForTabIds.has(tabId)) {
    suppressGroupChangeForTabIds.delete(tabId);
    return;
  }

  // A tab leaving a group entirely (changeInfo.groupId ===
  // TAB_GROUP_ID_NONE) has no corresponding correction kind to send --
  // rules.py's moved_tab requires a real to_group, and there's no
  // "ungrouped_tab" correction at all. Only a move *into* a group (or
  // between groups) is representable.
  if (changeInfo.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) return;

  const targetId = tabTargetIds.get(tabId);
  const engineGroupId = engineGroupIdByChromeGroupId.get(changeInfo.groupId);
  if (!targetId || !engineGroupId) {
    console.warn(
      "tidepool: skipping moved_tab correction, no known target_id/engine group_id yet for",
      tabId,
      changeInfo.groupId,
    );
    return;
  }

  send({ type: "correction", action: "moved_tab", target_id: targetId, to_group: engineGroupId });
});

chrome.tabGroups.onUpdated.addListener((group) => {
  const previous = lastKnownGroupProps.get(group.id);
  lastKnownGroupProps.set(group.id, { title: group.title, color: group.color });

  if (suppressGroupEventForGroupIds.has(group.id)) {
    suppressGroupEventForGroupIds.delete(group.id);
    return;
  }

  // onUpdated fires for *any* property change (collapse/expand included)
  // -- only an actual color change has a correction kind to report
  // (rules.py has no rename correction at all, so a title-only change is
  // deliberately not reported either).
  if (!previous || previous.color === group.color) return;

  const engineGroupId = engineGroupIdByChromeGroupId.get(group.id);
  if (!engineGroupId) {
    console.warn("tidepool: skipping recolored_group correction, no known engine group_id yet for", group.id);
    return;
  }

  send({ type: "correction", action: "recolored_group", group_id: engineGroupId, color: group.color });
});

chrome.tabGroups.onMoved.addListener(async (group) => {
  if (suppressGroupEventForGroupIds.has(group.id)) {
    suppressGroupEventForGroupIds.delete(group.id);
    return;
  }

  const engineGroupId = engineGroupIdByChromeGroupId.get(group.id);
  if (!engineGroupId) {
    console.warn("tidepool: skipping reordered_group correction, no known engine group_id yet for", group.id);
    return;
  }

  // Same approximation as syncExistingGroups() above: a group's position
  // isn't a direct Chrome API field, so it's read back as the lowest tab
  // index among the group's own current members, right after the move.
  const memberTabs = await chrome.tabs.query({ groupId: group.id });
  if (memberTabs.length === 0) return;
  const position = Math.min(...memberTabs.map((t) => t.index));

  send({ type: "correction", action: "reordered_group", group_id: engineGroupId, position });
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
// in-memory focusStartedAt/tabTargetIds/pendingTargetAcks state.
// Acceptable for this stage -- revisit with chrome.storage.session if
// this needs to survive worker restarts before it ships for real.
