// The sessions overlay (SPEC.md §10 + the "restore as a cluster" idea --
// see CLAUDE.md's session on this). A real OS dock/taskbar has no concept
// of one icon representing a bundle of unrelated windows/apps, so this
// panel is Tidepool's own stand-in for that: one card per detected
// session, "restore" reopens its tabs (in their own window, via the
// extension) and relaunches its apps (in-process, via the native
// relaunch commands), "delete" tears the whole thing down -- gracefully
// quits the apps and closes the tab window.
//
// Deliberately a functional first pass, not SPEC.md §6.3's dedicated
// design pass (that hasn't happened yet, per CLAUDE.md) -- this exists
// to make the restore/delete-cluster feature real and usable, not to be
// the final three-panel visual design.

const { invoke } = window.__TAURI__.core;

const listEl = () => document.querySelector("#session-list");
const statusEl = () => document.querySelector("#status-msg");
const cardTemplate = () => document.querySelector("#session-card-template");

function showStatus(text) {
  const el = statusEl();
  el.textContent = text;
  el.hidden = !text;
}

function formatWhen(startedAtMs, endedAtMs) {
  const started = new Date(startedAtMs).toLocaleString();
  return endedAtMs ? `${started} (ended)` : `${started} (still going)`;
}

async function loadSessions() {
  showStatus("Loading sessions…");
  try {
    const response = await invoke("list_session_clusters");
    if (response.type === "error") {
      showStatus(`Couldn't load sessions: ${response.message}`);
      return;
    }
    renderSessions(response.sessions || []);
    showStatus("");
  } catch (e) {
    // Most likely cause: the engine isn't running (see
    // CLAUDE.md's "Engine-not-running is a real, expected state").
    showStatus(`Couldn't reach the Tidepool engine: ${e}`);
  }
}

function renderSessions(sessions) {
  const list = listEl();
  list.innerHTML = "";

  if (sessions.length === 0) {
    const empty = document.createElement("li");
    empty.className = "session-empty";
    empty.textContent = "No sessions detected yet -- keep using your browser and apps, and one will show up here.";
    list.appendChild(empty);
    return;
  }

  for (const session of sessions) {
    const node = cardTemplate().content.cloneNode(true);
    const card = node.querySelector(".session-card");
    node.querySelector(".session-label").textContent = session.label || "Untitled session";
    node.querySelector(".session-meta").textContent =
      `${session.member_count} item${session.member_count === 1 ? "" : "s"} — ` +
      formatWhen(session.started_at, session.ended_at);

    const errorEl = node.querySelector(".session-card-error");
    const restoreBtn = node.querySelector(".restore-btn");
    const deleteBtn = node.querySelector(".delete-btn");

    restoreBtn.addEventListener("click", async () => {
      await runAction(restoreBtn, errorEl, async () => {
        const result = await invoke("restore_session_cluster", { sessionId: session.id });
        if (result.relaunch_errors && result.relaunch_errors.length > 0) {
          return `Restored, but some apps didn't relaunch: ${result.relaunch_errors.join("; ")}`;
        }
        return null;
      });
    });

    deleteBtn.addEventListener("click", async () => {
      await runAction(deleteBtn, errorEl, async () => {
        const result = await invoke("delete_session_cluster", { sessionId: session.id });
        if (result.quit_errors && result.quit_errors.length > 0) {
          return `Deleted, but some apps didn't quit: ${result.quit_errors.join("; ")}`;
        }
        card.remove();
        return null;
      });
    });

    list.appendChild(node);
  }
}

async function runAction(button, errorEl, action) {
  button.disabled = true;
  errorEl.hidden = true;
  try {
    const warning = await action();
    if (warning) {
      errorEl.textContent = warning;
      errorEl.hidden = false;
    }
  } catch (e) {
    errorEl.textContent = `Failed: ${e}`;
    errorEl.hidden = false;
  } finally {
    button.disabled = false;
  }
}

window.addEventListener("DOMContentLoaded", () => {
  document.querySelector("#refresh-btn").addEventListener("click", loadSessions);
  loadSessions();
});
