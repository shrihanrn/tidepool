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
  engine/          # Rust crate — graph, decay scoring, clustering, sessions, rules
  extension/       # TypeScript, Manifest V3, Chromium-based browsers
  app/             # Tauri v2 shell — native messaging bridge, OS integrations, UI host
  docs/            # SPEC.md (build spec) and the original cofounder brief
```

Three pieces, each independently ownable. The extension stays dumb on
purpose — all the real logic lives in `engine/`, called from `app/` — so
supporting another browser later just means writing a new sensor, not
building a second product.

## Status 🚧

**Step 1 of `SPEC.md` §14 is done:** schema, rollup job, and the native
messaging bridge skeleton, no UI yet. Concretely:

- `engine/` — real SQLite schema (§4.1), a tested 30-day rollup job
  (§4.2), and target-identity hashing. Not a stub anymore.
- `app/src-tauri` — a `tidepool-native-host` binary implementing Chrome's
  actual native messaging wire protocol (length-prefixed frames, not the
  newline-delimited placeholder `SPEC.md` §7 originally sketched), wired
  to the same storage layer as the GUI app.
- `extension/` — sends real focus events (tab, title, dwell time) to the
  native host over `chrome.runtime.connectNative`.

Verified end-to-end with a simulated Chrome message → a real row landing
in SQLite. See [`docs/NATIVE_MESSAGING.md`](docs/NATIVE_MESSAGING.md) for
the one manual step needed to register the bridge locally (this becomes
automatic once there's a real installer).

Still ahead, in order per §14: the app-side sensor (app focus/idle, no
extension dependency), then the actual engine (graph, decay, tiers,
clustering — built against real logged data, not fixtures), then actions,
then UI. UI is deliberately last.

## Privacy 🔒

Local-only in v1. No server, no accounts, nothing phones home. One SQLite
file per profile, sitting on your machine and nowhere else.

## Docs 📄

- [`docs/SPEC.md`](docs/SPEC.md) — the full build spec: schema, tiering,
  panel behavior, notification rules, build order.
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
# app (Tauri shell)
cd app
npm install
npm run tauri dev

# engine (Rust crate)
cd engine
cargo build

# extension
# chrome://extensions → Developer mode → Load unpacked → select extension/
```
