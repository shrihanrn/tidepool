# Tidepool 🌊

> Other tools organize what's on your screen. Tidepool learns how you work
> and organizes around that.

Tidepool is a desktop app (macOS + Windows) that watches how you actually
work — across browser tabs and running apps — and keeps your machine
organized around it. The trick: it groups by **behavior**, not page titles.
If you keep bouncing between two tabs, they're related, no matter what
their titles say. Every other tab manager reads content and forgets
everything the second it's done. Tidepool remembers, and it gets more
"you" the more you correct it. 🧠

It's a real native app, not a browser extension. The extension is just a
thin sensor/actuator — think printer driver, not the printer. All the
brains (storage, scoring, decisions) live in the app itself.

## How it works ⚙️

- **Co-occurrence graph** — nodes are tabs, apps, files; edges are how
  often you switch between them, decaying over time and getting reinforced
  when you come back. Two tabs you ping-pong between 40 times are related,
  full stop.
- **Four-tier decision system**, cheapest and most trustworthy signal
  first: stuff you did on purpose (pinned, manually grouped — never gets
  overridden, ever) → rules learned from your corrections → graph/embedding
  similarity → an on-device LLM call, only used to *name* clusters.
- **Corrections become rules, not training data.** No fine-tuning, no
  waiting on hundreds of examples — it listens the first time you correct
  it, and every decision can be explained in one sentence. ✅
- **Sessions capture themselves.** No "save" button — a dense burst of
  tabs/apps/files used together gets bundled automatically and is
  restorable in one click. ⏪

## The three panels 🪟

| Panel | Answers | Reads |
|---|---|---|
| **Now** 🔵 | What's open right now | Current tabs + apps, an organize button, a rundown of what looks done |
| **You** 🟢 | What do you actually pay attention to | Weekly focus time, stuff you opened and ghosted, your most-reopened tab, decay-ranked bookmarks |
| **Back** 🟣 | What were you doing, get you back | Auto-captured session library, one-click restore |

## Repo layout 🗂️

```
tidepool/
  engine/          # Python — schema, storage, rollup, decay/scoring (once built), the engine's socket server
  extension/       # TypeScript, Manifest V3, Chromium-based browsers
  app/             # Tauri v2 shell — GUI process + native_host.rs (the extension-facing relay binary)
  docs/            # SPEC.md, the Python migration doc, the cofounder brief, setup/bridge docs
```

Three independent **processes** at runtime, not three linked libraries.
The engine (Python) is the sole owner of the SQLite file — neither Rust
process touches it directly. The extension stays dumb on purpose, and so
does `native_host.rs` now too: it's a thin relay between Chrome's wire
format and the engine's socket, no storage logic of its own. See
[`CLAUDE.md`](CLAUDE.md) for the full three-process diagram.

## Status 🚧

**Step 1 of `SPEC.md` §14 is done — and the engine has since moved from
Rust to Python** (see [`docs/MIGRATION-python-engine.md`](docs/MIGRATION-python-engine.md)
for the full reasoning: the original Rust choice depended on a teammate
who's no longer on the project). Concretely, on the current architecture:

- `engine/` (Python) — real SQLite schema (§4.1), a tested 30-day rollup
  job (§4.2), target-identity hashing, and a local socket server that
  both Rust processes connect to as independent clients.
- `app/src-tauri` — the GUI process spawns the engine itself on launch;
  `native_host.rs` is now a thin relay between Chrome's real native
  messaging wire protocol (length-prefixed frames, not the
  newline-delimited placeholder `SPEC.md` §7 originally sketched) and the
  engine's socket. Neither Rust process touches SQLite directly anymore.
- `extension/` — sends real focus/close events (tab, title, dwell time)
  to `native_host.rs` over `chrome.runtime.connectNative`, unchanged by
  the language migration.

Verified end-to-end against a real Chrome browser — real tab titles,
domains, and dwell times landing in SQLite through the full path
(extension → relay → engine socket → SQLite), and the GUI app confirmed
spawning and connecting to the engine as its own independent client. See
[`docs/NATIVE_MESSAGING.md`](docs/NATIVE_MESSAGING.md) for the one manual
step still needed to register the bridge locally (this becomes automatic
once there's a real installer).

Still ahead, in order per §14: the app-side sensor (app focus/idle, no
extension dependency), then the actual engine logic (graph, decay, tiers,
clustering — none of which exists yet in either language, in `engine/tidepool_engine/`),
then actions, then UI. UI is deliberately last.

## Privacy 🔒

Local-only in v1. No server, no accounts, nothing phones home. One SQLite
file per profile, sitting on your machine and nowhere else.

## Docs 📄

- [`docs/SPEC.md`](docs/SPEC.md) — the full build spec: schema, tiering,
  panel behavior, notification rules, build order.
- [`docs/MIGRATION-python-engine.md`](docs/MIGRATION-python-engine.md) —
  the change order moving the engine from Rust to Python, and the
  two-bridge process architecture that came out of it.
- [`docs/PIVOT-context-sessions.md`](docs/PIVOT-context-sessions.md) —
  accepted change order evolving Tidepool into intent-driven context
  sessions (voice/typed commands, side-panel overlay, recall, cloud LLM).
  Accepted 2026-10-09.
- [`docs/tidepool-cofounder-brief.pdf`](docs/tidepool-cofounder-brief.pdf) —
  the original positioning + reasoning doc.
- [`docs/NATIVE_MESSAGING.md`](docs/NATIVE_MESSAGING.md) — how to register
  the extension ↔ app bridge locally for testing.
- [`docs/COFOUNDER_SETUP.md`](docs/COFOUNDER_SETUP.md) (macOS) /
  [`docs/COFOUNDER_SETUP_WINDOWS.md`](docs/COFOUNDER_SETUP_WINDOWS.md)
  (Windows) — hand one of these to a new machine and let Claude Code
  drive setup.

## Development 🛠️

```bash
# app (Tauri shell) — this also spawns the engine itself on launch
cd app
npm install
npm run tauri dev

# engine (Python) — only needed standalone for testing; the app spawns it automatically
cd engine
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -v
python -m tidepool_engine.main

# extension
# chrome://extensions → Developer mode → Load unpacked → select extension/
```
