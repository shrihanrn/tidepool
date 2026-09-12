# Migration: engine moves from Rust to Python

This document is a change order against `SPEC.md`, not a replacement for it.
Read `SPEC.md` first if you haven't already — this file only covers what's
different as a result of the language switch. Everything in `SPEC.md` not
mentioned here is unchanged.

**Context for why this is happening**: the original Rust choice for the
engine was built around a specific person's skillset who is no longer on
the project. The native shell stays Rust (Tauri) — that choice was made
independently and still holds. Only the engine changes language.

### 0. Decision record — why Python, why not Java, why not all-Rust

Recorded here because this was argued through explicitly and the reasoning
matters more than the conclusion for anyone revisiting it later.

**Why not all-Rust.** The case for keeping the engine in Rust depended
entirely on having someone fluent in it on the team. That person is gone.
With zero Rust experience across the remaining team, an all-Rust engine
becomes a component nobody can independently read, debug, or hand-tune —
every change would have to go through an AI coding assistant rather than
being something a founder can open and edit directly. That's a fragile
position specifically for the engine, because the engine is the one piece
that gets constantly hand-tuned against real usage data once the app is
running — decay constants, eviction thresholds, the reopen-count
conditions in §8.2. The team needs to be able to reason about that code
themselves.

**Why Python over Java, given equal comfort in both.** The deciding factor
was what the engine's job actually looks like over time: months of
iterating against real behavioral data pulled out of SQLite, not writing
performance-critical code once and leaving it alone. Python's iteration
loop for that — REPL, no compile step, load the data and poke at it
directly — fits that job better than Java's does. Java's genuine advantage
is packaging: `jlink`/`jpackage` is a more mature story for shipping a
bundled runtime inside a native installer than Python's PyInstaller/Nuitka
route, and that gap widens fast if the engine ever needs heavy native
dependencies. It shouldn't — this workload is graph traversal and score
arithmetic over rows already in SQLite, not numerically heavy computation
— so that packaging risk is accepted as manageable rather than treated as
disqualifying.

**Why the shell stays Rust despite the same zero-Rust-experience problem.**
This was raised explicitly and the answer is that the shell's code is
comparatively write-once plumbing — OS permission dialogs, Tauri
boilerplate, dock/taskbar APIs — not something that gets hand-edited weekly
the way the engine's tuning constants do. Leaning on an AI coding assistant
for that piece on an ongoing basis is an acceptable tradeoff in a way it
isn't for the engine. If that stops being true — if the shell turns out to
need frequent hand-modification too — this is worth revisiting, but it
wasn't a close call at decision time.

---

## 1. What does NOT change

Confirm these are untouched before doing anything else — do not re-do this
work:

- **The SQLite schema** (`SPEC.md` §4.1). Every `CREATE TABLE` statement is
  language-neutral SQL and stays exactly as written.
- **The extension** (`extension/`, TypeScript, Manifest V3). No browser
  runtime supports Python — this was never in question.
- **The extension ↔ app wire contract** (`SPEC.md` §7 — the message shapes
  the extension sends and expects). This is already built and confirmed
  working and does not change. **This is narrower than "don't touch
  `native_host.rs`"** — see §2.3 below. The protocol the extension speaks
  is frozen; what the Rust code does internally with that traffic is not,
  because it currently writes directly to SQLite and can no longer do that
  under the ownership rule in §2.1.
- **Every product decision** in `SPEC.md` — the tier system, decay and
  reinforcement scoring, group maintenance, group ordering, sessions,
  observations, the machine layer. The *behavior* the engine must produce
  is identical. Only the language implementing it changes.

## 2. What changes: the engine becomes a separate Python process

Previously the engine was a Rust crate (`engine/`), called directly, in
the same process as the Tauri app shell. That in-process call is no longer
possible across a language boundary, so the engine becomes its **own local
process** that other processes talk to over a bridge, using the same
newline-delimited JSON message shapes already used for the extension
bridge (§7), carried over a local socket rather than stdio — see §2.3 for
why stdio doesn't work here. Two bridges now exist, not one, and the
engine has two independent kinds of client, not one:

```
extension (TS) ──bridge 1, wire contract unchanged──▶ native_host.rs (Rust)
                                                              │
                                              bridge 2, TCP 127.0.0.1 (§2.4)
                                                              │
                                                              ▼
Tauri GUI app (Rust) ──bridge 2, same port──▶          engine (Python)
                                                              │
                                                              ▼
                                                    SQLite (single owner)
```

`native_host.rs` and the Tauri GUI app are both independent local
processes with no parent-child relationship to each other or to the
engine. Both connect to the engine's socket directly as peers — see §2.3.

### 2.1 Ownership boundaries — read this carefully, it's the important part

To avoid two processes writing to the same SQLite file at once (a real
source of "database is locked" bugs under concurrent multi-process
access), responsibility splits cleanly:

- **The Python engine is the sole owner of the SQLite database.** It is
  the only process that opens the file. All reads and all writes go
  through it.
- **Neither Rust process ever opens the SQLite file directly.** Not the
  Tauri GUI app, and not `native_host.rs`. Even for things the GUI app
  observes itself — application focus/idle events, dock state — it sends
  those as events over bridge 2 to the engine, which writes them. Same
  pattern already used for the extension: the sensor reports, it doesn't
  decide, and now it also doesn't persist.
- **The Tauri GUI app owns**: OS integration (permissions, dock/taskbar
  manipulation, graceful quit, window placement), spawning and supervising
  the engine process, and hosting the UI.
- **`native_host.rs` owns**: speaking the unchanged extension wire
  contract, and translating that traffic into bridge 2 messages sent
  directly to the engine. It does not go through the GUI app to get there
  — see §2.3 for why.
- **The Python engine owns**: the schema and all data access, the
  co-occurrence graph, decay/reinforcement scoring, clustering, group
  maintenance and ordering (§5), session detection (§10), rules (§5.1
  Tier 1, learned corrections), the rollup job (§4.2), and observation
  generation (§8).

This is a cleaner separation than the single-process version had, not just
a workaround for the language split — worth keeping even if the engine
ever moves language again.

### 2.2 Packaging — do not depend on system Python

The Python engine must **not** assume the end user has Python installed.
This is a consumer desktop app; requiring a system Python install is not
acceptable and will break for most users.

- Freeze the Python engine into a standalone executable (PyInstaller,
  Nuitka, or similar) and bundle it alongside the Rust binary in the
  Tauri build, the same way a compiled sidecar binary would ship.
- The Rust app shell spawns this frozen executable as a subprocess on
  launch, the same way a browser spawns a native messaging host.
- **OPEN**: exact freezing tool and build integration into the Tauri
  bundler — pick based on what's actually smoothest to wire into the
  existing build once someone tries it, don't over-plan this up front.

### 2.3 Bridge 2 transport: a local socket, not stdio — and why

This was a gap in the first version of this document, found during
implementation, not anticipated up front. Recorded here in the same spirit
as §0, because the reasoning matters for anyone touching this later.

**The gap**: stdio only connects a process to its direct parent.
`native_host.rs` is spawned fresh by Chrome every time the extension
connects — it is not a child of the Tauri GUI app, and it is not a child
of the engine either. Under the ownership rule in §2.1, `native_host.rs`
needs to reach the engine (it can no longer write to SQLite itself), but
there is no parent-child relationship to carry a stdio pipe between them.
The original version of this document didn't address this because it only
considered the GUI app as bridge 2's client.

**The decision (superseded by §2.4 below)**: the Python engine listens on
a local **Unix domain socket** on macOS, and a local **named pipe** on
Windows, at a fixed, well-known path. Both the Tauri GUI app and every
`native_host.rs` instance connect to it as independent peer clients. The
engine must support multiple concurrent client connections. Message
shapes (§3) are unchanged — this is a transport-layer decision, not a
protocol change.

**Why not route `native_host.rs` through the GUI app instead** (the other
option considered): it doesn't remove the need for a local socket, it
just relocates it — `native_host.rs` isn't the GUI app's child either, so
reaching the GUI app has the exact same transport problem one hop earlier.
It also makes the GUI app both a socket server (for `native_host.rs`) and
a socket client (of the engine) at once, which is more code and another
failure point, for no reduction in what the engine itself has to handle —
a socket server with two kinds of client isn't meaningfully harder to
build than one with a single client type.

**What this means for `native_host.rs` concretely**: its direct calls into
the Rust engine crate's storage functions (whatever this session built as
`storage::upsert_target`, `storage::insert_event`, or similar) need to
come out entirely, replaced with constructing and sending the equivalent
bridge 2 `event` message (§3) over the socket. This is real, necessary
work on that file's internals. Its wire contract with the extension —
what messages it accepts and replies with on the Chrome-facing side — does
not change at all.

**Engine availability**: if the Tidepool app isn't running, the engine
isn't running, and the socket doesn't exist. `native_host.rs` should
detect this and respond to the extension with a not-ready state rather
than erroring or blocking the browser. This is not a new failure mode
introduced by this migration — the machine layer (`SPEC.md` §9) already
assumes Tidepool runs persistently in the background to do continuous
application observation at all, so "the app needs to be running for
Tidepool to do anything" was already true. It was just invisible before,
because the app and the engine were one binary.

**This OPEN item is resolved by §2.4** — the Unix-socket/named-pipe split
this section describes was replaced with a single cross-platform
transport before the Windows side was ever built.

### 2.4 Revision: bridge 2 is a loopback TCP socket, not Unix socket / named pipe

Found while implementing §4 step 4 — the plan in §2.3 above was to build
a Unix domain socket on macOS now and a Windows named pipe later. Before
writing the Windows half, it became clear that split was solving a
problem that doesn't need solving: nothing about bridge 2 needs a
filesystem-backed socket or Windows IPC primitive specifically, it just
needs *some* channel two independent local processes can both connect to
as peers. A plain TCP socket bound to `127.0.0.1` does exactly that, with
identical code on every OS.

**The decision**: the engine listens on `127.0.0.1:47823` (an arbitrary
fixed port, chosen once). Both the Tauri GUI app and every
`native_host.rs` instance connect to it the same way §2.3 already
specified — as independent peer clients, same message shapes (§3),
same "engine owns SQLite" rule (§2.1). Only the transport changed.

**Why this is a strict improvement, not just a shortcut**:
- No `#[cfg(unix)]`/`#[cfg(windows)]` split in `native_host.rs` — one
  `TcpStream`, one code path, works everywhere Rust's standard library
  runs.
- No separate Windows code path in the engine either — `asyncio.start_server`
  is fully cross-platform, unlike its Unix-socket-specific sibling.
- Removes the Windows gap entirely instead of requiring someone to write
  and test Windows-native-API code (`pywin32` or raw named-pipe calls)
  neither the original implementer nor anyone without a Windows machine
  in front of them could easily verify.

**On exposure**: a TCP port on `127.0.0.1` is technically reachable by
any local process on the machine that knows the port number, whereas a
Unix socket file can be restricted by filesystem permissions to the
current user. In practice this isn't a meaningfully different threat
model for Tidepool specifically — it's a single-user local desktop app
with no multi-tenant/shared-machine story in scope anywhere in `SPEC.md`,
and the port isn't exposed to the network (bound to loopback only, never
`0.0.0.0`). Revisit if that stops being true — e.g. if Tidepool is ever
used in a shared-machine context, which nothing currently plans for.

## 3. Bridge 2 protocol: engine ↔ its two clients

Same message style as bridge 1 (§7 in `SPEC.md`) for consistency —
newline-delimited JSON, now carried over the TCP socket described in §2.4
rather than stdio. Both the Tauri GUI app and `native_host.rs` speak this
same protocol to the engine as independent clients. Neither client ever
makes engine-level decisions; they report and request.

```jsonc
// Either client → Engine
{ "type": "event", "kind": "focus", "target": { "kind": "app", "app_bundle_id": "...", "title": "..." }, "ts": 1234567890 }
{ "type": "event", "kind": "idle", "target_id": "...", "ts": 1234567890 }
{ "type": "correction", "action": "moved_tab", "target_id": "...", "from_group": "...", "to_group": "..." }
{ "type": "request_organize" }
{ "type": "request_rundown" }
{ "type": "request_sessions" }
{ "type": "request_session_restore", "session_id": "..." }
{ "type": "set_notification_setting", "kind": "...", "push_enabled": true }
{ "type": "set_preference", "text": "..." }          // the one-line preference field, §6

// Engine → either client
{ "type": "organize_plan", "groups": [...], "evictions": [...], "dock_order": [...] }
{ "type": "rundown", "dead_groups": [...], "dead_tabs": [...], "resource_cost": [...] }
{ "type": "session_list", "sessions": [...] }
{ "type": "session_restore_plan", "tabs": [...], "apps": [...], "files": [...], "window_bounds": [...] }
{ "type": "observation", "kind": "...", "payload": {...}, "should_push": true }   // drives §8 notification decision
{ "type": "ledger", "entries": [...] }               // the learned-about-you screen, §8.4
{ "type": "ack" }
```

`target.kind: "tab"` events and organize/session requests will in practice
come from `native_host.rs` (relaying extension traffic per §2.3); app/dock
events and OS-level requests come from the GUI app. The engine doesn't
need to treat the two clients differently at the protocol level — it's the
same message set either way.

This mirrors bridge 1's shape deliberately — anyone who understands one
bridge understands the other. Extend message types as implementation
surfaces gaps; the principle (engine decides and persists, both clients
only execute OS-level or browser-level actions and report what they see)
is not open for revision.

## 4. Porting checklist — what to actually do, in order

Given the schema, `storage.rs`/`hash.rs`, the rollup job and its tests,
and the bridge 1 wire contract are already built:

1. **Do not touch the extension, and do not touch bridge 1's wire
   contract** — what `native_host.rs` accepts from and replies to the
   extension. Confirm this stays byte-for-byte identical throughout this
   migration. Its *internals* do change — see step 5.
2. **Stand up the Python project** (`engine/`, now Python — see §5 below
   for structure) with the existing schema (§4.1) applied via Python's
   `sqlite3` (stdlib is sufficient, no need for an ORM at this scale).
3. **Port the rollup job** from the existing Rust implementation to
   Python, against the same schema, same 30-day raw retention /
   daily-aggregate rollup behavior, same test cases ported alongside it.
   This is pure logic, no architecture change — should be a fairly
   mechanical port.
4. **Build the bridge 2 socket server** (§2.3, §3) in the engine — start
   with just `event` and `ack` working end to end over the socket before
   building out organize/rundown/sessions. Test it with two simultaneous
   client connections deliberately, not just one, since handling both the
   GUI app and `native_host.rs` concurrently is the actual point of using
   a socket instead of stdio.
5. **Rework `native_host.rs`'s internals**: remove its direct calls into
   the Rust engine crate's storage functions (`storage::upsert_target`,
   `storage::insert_event`, or whatever this session named them) and
   replace them with constructing and sending the equivalent bridge 2
   `event` message to the engine's socket. This is real, necessary work,
   not a violation of step 1 — step 1 is about the extension-facing wire
   contract, not this file's internals.
6. **Re-point the GUI app's own OS-level observation** (app focus/idle,
   dock state) to send events over bridge 2 the same way, if any direct
   SQLite access exists from the original single-process design. After
   this migration, neither Rust process should have any code that opens
   the SQLite file.
7. **Implement the engine logic** (§5 co-occurrence/decay/tiers/
   maintenance/ordering, §10 sessions) fresh in Python against `SPEC.md`
   — this was likely not fully built yet in Rust given schema/rollup/bridge
   was the reported state, so this is probably new work either way, just
   confirm nothing here was already implemented and needs porting rather
   than writing.

With step 5 done, extension traffic already flows extension →
`native_host.rs` → engine directly, and organize requests triggered from
the UI already flow GUI app → engine directly — there's no separate
relay step needed once both processes speak bridge 2 to the engine
themselves.

## 5. Python project structure (suggested)

```
engine/
  pyproject.toml
  tidepool_engine/
    __init__.py
    db.py            # schema application, connection handling — sole DB access point
    rollup.py         # §4.2 job
    graph.py          # §5.2 co-occurrence graph
    scoring.py        # §5.3 decay/reinforcement/spreading activation
    tiers.py          # §5.1 tier resolution
    maintenance.py    # §5.4 eviction/relocation/dead-weight
    ordering.py       # §5.6 group ordering
    sessions.py        # §10 session detection and restore-plan building
    rules.py          # §5.1 Tier 1 learned rules
    observations.py   # §8 observation generation, notification gating
    bridge.py         # socket protocol handler, §2.4/§3 above
    main.py           # entrypoint spawned by the Rust shell
  tests/
```

**OPEN**: dependency choices beyond the standard library — likely nothing
exotic is needed (graph/scoring logic is arithmetic over rows already in
SQLite), but if a real graph library ends up wanted, evaluate then rather
than pre-selecting one now.

## 6. What this migration does not change about timeline or scope

This is a language and process-boundary change, not a scope change.
Nothing in `SPEC.md` §§1, 3, 6, 8, 9, 11–15 is affected by this document.
The "no fixed ship date, build the full spec" instruction from the prior
revision of `SPEC.md` still applies — this migration doesn't reintroduce
a deadline, and it doesn't trim anything that was previously in scope.
