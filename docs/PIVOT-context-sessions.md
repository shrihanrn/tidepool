# PIVOT: Context sessions (proposed change order against SPEC.md)

**Status: ACCEPTED by the founder, 2026-10-09.** Not yet reviewed by
Saarang or Mukil. Items marked OPEN in this doc are still
undecided: do not build anything that depends on them without asking
the founder first.

Role: same as `MIGRATION-python-engine.md`. Where this doc
and `SPEC.md` disagree on product direction, storage, privacy or UI
order, this doc wins. Everything not listed under "What this supersedes"
(schema, Tier 0 rules, tiering, scoring, decay) is untouched.

Section references (§) are to `SPEC.md`. Facts about what is already
built come from `CLAUDE.md`.

## 1. The pivot in one paragraph

Tidepool stops being a passive organizer and becomes the layer that sets
the computer up around what the user is doing. The unit of computing
moves from the app/window to the **context**. The user says (or types)
"I'm studying physics" and their physics setup opens. "I'm done, I want
to watch Netflix" snapshots the physics context, closes what it safely
can, stores it as a past session, and opens the next context. By the time
the user sits down, background organization has already happened, so they
are not met with a pile of apps and windows. The behavioral engine stays:
it is what makes "physics" mean *this user's* physics.

Proposed product line: **Tidepool sets up your computer around what
you're doing, and remembers how you work.** §1 says to use its own
positioning line ("Other tools organize what's on your screen. Tidepool
learns how you work and organizes around that.") "exactly, everywhere."
**OPEN (founder):** keep the §1 line as the mechanism tagline and add the
line above as the product line, or replace it. §1's rule that copy must
never say "trained on behavioral data" still applies.

## 2. What this builds on (already done, per CLAUDE.md)

The pivot is mostly a front door, labeled sessions, an overlay, and a
cloud intent layer over machinery that exists:

| Pivot need | Already built |
|---|---|
| Sessions captured automatically | `sessions.py` (30-minute gap detection, auto-labels) |
| Reopen a past context | `request_session_restore`, restore plan (tabs by domain, apps) |
| Command channel to the extension | `queue_session_command` / `poll_session_commands` / `record_session_window` (alarm-polled) |
| Restore as one unit | `restore_session_cluster`: apps relaunched in-process, tabs opened in a dedicated Chrome window |
| End and close a context | `delete_session_cluster`: gracefully quits allowlisted apps, closes the window |
| First visible UI | A first Sessions panel in `app/src/` (functional, not the §6.3 design pass) |
| Group apps into named clusters | `clustering.cluster_apps`, `request_dock_clusters` (decision logic and naming, nothing persisted) |
| Arrange on request | `organize_plan`, `dock_order`, Dock reorder (macOS), taskbar reorder (Windows, UWP only) |
| Cost-aware shaping | Per-app memory/CPU sampling on both sensors, `resource_cost.py`, quit candidates |
| Know why something happened | The ledger (§8.4), deep clean mode, time-share lookup |
| Semantic content signal | Local embeddings (`fastembed`), already in clustering |
| Overlay feasibility | Hover-detection spikes viable on both platforms |

Restore/delete clusters are verified live on macOS only. The Windows
branch has never run on real Windows hardware.

## 3. Blocks

1. **Auto-organization** (exists; finish and surface). Already organized
   when the machine is opened.
2. **Search and recall** (new). "Pull up everything from the t-shirts I
   was shopping for last week" reassembles that context, organized.
3. **Usage / sessions** (new). Intent-driven, with an explicit lifecycle
   (section 5). Includes load-aware shaping: don't launch, suspend or
   suggest quitting what the current context doesn't need. Tidepool
   cannot allocate RAM (the OS owns that); it shapes what runs.

## 4. Decisions made

| Decision | Choice | Supersedes |
|---|---|---|
| Cloud LLM | Allowed, for intent parsing and cluster naming | §3 "local-only, nothing leaves your machine"; §1 and §5.1 Tier 3 "on-device, naming only" |
| Where clusters live | An overlay, not the Dock/taskbar | Dock/taskbar reordering stays as optional ordering |
| Overlay form | Thin **side panel**, edge-docked, collapsed by default | n/a |
| Storage | Sliding retention windows: 12 months for rollups and sessions, user-adjustable (section 7) | §4.2 "sessions kept indefinitely" |
| Autonomy | Reversible actions autonomous; closing is snapshot-first | Extends §9.1, does not loosen it |

**OPEN:** target user (students, knowledge workers, other), voice provider, LLM
provider and key model (section 8), whether the overlay replaces or
accompanies the Now/You/Back panels (section 9), which window-layout
actions ship in v1.

## 5. Session lifecycle

**intent -> plan -> snapshot -> execute -> learn**

- *Intent*: typed or spoken, parsed by the cloud LLM into a structured
  command (start / end / switch / recall / arrange).
- *Plan*: the engine builds an action list from matching past sessions
  and the graph. Apps/tabs shared between the old and new context are
  diffed so only what the next context doesn't need is closed.
- *Snapshot*: before anything closes, the outgoing context is saved and
  the save confirmed. **Closing is only allowed after the snapshot is
  stored.**
- *Execute*: through the existing command queue, extension actions and
  native relaunch/quit. Closes are graceful only; anything that can't
  close cleanly (unsaved document, half-filled form) is flagged to the
  user, never skipped silently.
- *Learn*: every explicit start/end is a **labeled boundary**, which is
  ground truth for what "physics" contains, and feeds the graph and the
  rules table the way corrections do today.

**Gap:** today sessions are only detected from time gaps and labeled by
`suggest_cluster_name`. Intent sessions need a source (`auto` | `intent`)
and the user's own label stored on the session, plus start/end commands
that create and close them explicitly.

## 6. Consent model

§9.1's hard rules stand: **always graceful quit, never force-quit, and
only applications on the user's allowlist are ever touched.**

- **Autonomous, with one-step undo:** reorder, group, open, arrange.
- **Snapshot first, then close, with a "restore?" undo:** closing when
  the user explicitly named the session being ended ("done with
  physics"). That is consent for that session only.
- **Never touched:** pinned tabs (Tier 0), anything not on the quit
  allowlist, and any app that refuses a graceful close.

Consequence to plan for: the real allowlist picker is onboarding UI that
doesn't exist yet, and the current allowlist is a placeholder. Until it
exists, "end session" can only close the Chrome window and a handful of
placeholder apps. Everything else stays open and is reported.

## 7. Storage: sliding windows

Decided 2026-10-09 (founder): 12 months for rollups and sessions, with
a user-adjustable setting for sessions (shorten, never silently
lengthen). Lengths are still starting values, tunable, in the same
spirit as `SWITCH_WINDOW_MS`:

| Data | Window | Notes |
|---|---|---|
| Raw `events` | 30 days | Existing (§4.2) |
| Daily rollups | 12 months | Existing table; feeds decay scoring |
| Session snapshots | 12 months default, user-adjustable | Replaces "kept indefinitely" |

Three consequences:

1. **Recall beyond 30 days works only because sessions are snapshotted
   separately from events.** Rollups drop per-event detail and cannot
   rebuild a session.
2. **Full URLs.** Restore is domain-only today because the schema stores
   only `url_hash`, a deliberate privacy choice (§4.1). Recall and a
   faithful restore need a stored URL on session members. This is a real
   privacy departure and should be recorded as one.
3. **Encryption at rest.** §4.2 leaves SQLCipher OPEN ("leaning yes").
   Storing full URLs makes that decision urgent. Recommendation: decide
   yes before full URLs are stored.

Users need delete-one-session and delete-by-date-range.

## 8. Cloud LLM rules

"Nothing leaves your machine" is no longer literally true. The promise
becomes: **your history stays on your machine; only what a request needs
is sent.**

- Send the request plus a compact context summary (cluster names,
  domains, app names).
- Do not send by default: raw URLs, page titles, page text, session
  history, embeddings.
- The cloud step is visible and opt-in. The provider's terms must not
  allow training on user data. Choose and document the provider before
  launch.
- The local naming heuristic stays as the offline/opt-out fallback.
- §8's notification copy rule applies to any spoken or written replies:
  observations, never instructions.

Architecture consequences:

- The Python engine can make the HTTPS call itself. The old wall was the
  JavaScript-only Prompt API (CLAUDE.md, clustering), which no longer
  applies, so no bridge change is required for this.
- **A provider key cannot ship inside a desktop app.** Either users bring
  their own key, or Tidepool runs a thin proxy that holds the key and
  rate-limits. A proxy is a server, which §3 and §12 ("no server until
  there is a concrete reason") rule out for v1. This is that reason, and
  it is an **OPEN founder decision** with cost and abuse-control
  implications.
- Reword the README "Privacy" section and any onboarding copy when cloud
  calls ship, not before.

## 9. Overlay (side panel)

- Tauri frameless, transparent, always-on-top window docked to a screen
  edge, collapsed by default, expanding on hover or a hotkey. Shows
  clusters and past sessions, click opens one, has the command box.
- Follows §6.3: dark-first (`#0E1113`, teal accent, hairline strokes),
  one accent color, no dense dashboards, nothing that needs scrolling to
  reach its primary action.
- **OPEN:** does it replace the Now/You/Back panels or accompany them?
  "Back" (session library, one-click restore) is the closest existing
  concept and is probably what the overlay's session list becomes.
- **Must not count as user activity.** The sensors currently log
  Tidepool's own window as an ordinary app (seen in the live checks in
  CLAUDE.md). Either the overlay must not take focus, or both sensors
  must ignore Tidepool, otherwise it pollutes the co-occurrence graph.
- Start at login, or "already organized when you open your laptop" is
  not true.
- §14 step 6 says to show value before asking for accessibility
  permissions. An overlay that appears at first launch pulls against
  that, so the first run needs a deliberate sequence.
- Edge cases to prototype early: fullscreen apps, multiple monitors,
  notch, auto-hidden Dock, taskbar on any edge, keyboard and screen-reader
  access.

## 10. What this supersedes

- §3: "local-only, no server, nothing leaves your machine" (cloud LLM,
  possibly a proxy). Marked final in the spec, so this needs the
  founder's explicit sign-off.
- §1 and §5.1 Tier 3: on-device LLM, naming only.
- §4.2: sessions kept indefinitely.
- §4.1: URLs stored only as hashes (for session members).
- §14 step 5 and the guidance not to jump ahead to UI: the overlay moves
  up.
- §3 "build v1 to the full spec, do not trim": the pivot adds scope, so
  this needs an explicit statement of what moves to make room.
- CLAUDE.md and README text asserting "entirely local" (reword when
  cloud calls ship).

## 11. Prerequisites, in order

1. **Sensors ignore Tidepool's own windows** (both platforms).
2. **Encryption-at-rest decision, then full URLs on session members,
   then the sliding-window retention job** with user-facing delete.
3. **Intent-session schema** (source, user label) and explicit
   start/end commands over the existing command queue.
4. **Start at login.**
5. **Cloud layer** and the key/proxy decision (section 8).
6. **Real quit-allowlist picker** (onboarding UI), or "end session" stays
   largely window-only.

Not a prerequisite, dropped from an earlier draft: engine-initiated
messages on bridge 2. The project already uses polling for notification
delivery and session commands, and the Python engine can call the cloud
directly. Revisit only if latency matters in practice.

## 12. Build order for the pivot

1. Close the OPEN decisions above.
2. Prerequisites 1-4.
3. Read-only overlay showing clusters and sessions the engine already
   computes (demo-able, proves the overlay approach).
4. Typed commands: start session, end session (snapshot -> close ->
   restore later), recall by description.
5. Test with 5-10 real target users. Success signal: they begin their
   session by telling Tidepool what they're doing instead of opening
   apps. Change course here if they don't.
6. Cloud layer, then voice, load-aware shaping, window layout and split
   screen (§10.2, already v1 scope but still blocked on accessibility-API
   work in both sensors).
7. Install flow: signing, notarization, bundling the Python engine
   (still OPEN in the migration doc).

## 13. Lanes (adjust as needed)

- Founder + Claude: spec, engine, overlay, cloud layer, intent schema.
- Saarang (Windows): sensor ignores Tidepool; verify
  `restore_session_cluster` / `delete_session_cluster` on real Windows
  hardware; taskbar identity coverage beyond UWP.
- Mukil (macOS): sensor ignores Tidepool; Accessibility permission flow;
  extension-side session execution.

## 14. Risks and unknowns

- **Platform vendors are building generic voice-to-launch** (Apple's
  Siri AI, OpenAI, Google). Not a lasting moat on its own. The edge is
  remembering the user's own setup, locally, and closing without losing
  work.
- **OS limits.** Neither macOS nor Windows has native app groups. As far
  as we know macOS has no public API to move windows between Spaces, and
  Windows virtual-desktop control is undocumented and shifts between
  builds. UNVERIFIED: check before planning around either.
- **Permissions and distribution.** Deep OS access can be tightened by
  the platforms. Distribution is outside the Mac App Store, with
  notarization on macOS and code signing on Windows.
- **Cold start.** In week one the engine knows nothing. Explicit
  start/end commands both fill the gap and teach the graph fastest.
- **Cumulative sensitivity.** Full URLs plus a cloud call is a larger
  trust surface than anything in v1 today. Section 7 and 8 are how it is
  contained.

## 15. Competitive notes (researched 2026-10; verify before external use)

- **ChatGPT Atlas** (OpenAI, macOS-only AI browser, launched 2025-10-21):
  OpenAI's own help page says it stops working 2026-08-09, folded into
  the ChatGPT desktop app and a browser extension. Overlap with Tidepool
  was limited to tab grouping inside its own browser.
- **OpenAI desktop "superapp"** (ChatGPT + Codex + browser): announced;
  no confirmed release date found. Goal-driven agent in its own
  environment, not an organizer of the user's existing apps.
- **Windows Recall / Screenpipe:** screen-recording memory. Rewind ended
  capture 2025-12-19 after Meta bought Limitless.
- **Siri AI (Apple), Gemini, ChatGPT Voice on desktop:** voice plus app
  actions, generic. Treat as the main long-term threat.
- **Arc / Dia / Workona:** browser-only tab organization.
- **Open gap:** cross-app, cross-browser, local behavioral memory plus an
  explicit session lifecycle (end -> snapshot -> close -> next). Not
  found in anything reviewed; the search was not exhaustive.
