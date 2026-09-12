# Tidepool — build specification

This is the complete spec for Tidepool, handed to Claude Code as the starting
reference for implementation. It captures every product and architecture
decision made during planning. Where something is genuinely undecided, it is
marked **OPEN** rather than guessed at.

Read this whole document before writing code. Ask before deviating from any
decision marked final — these were argued through, not assumed.

**Amendment**: `docs/MIGRATION-python-engine.md` is a change order against
this document — the engine (§5, referenced below as a Rust crate) has
since moved to Python, run as its own process, reached over a local
socket. That migration is implemented and verified. Everywhere this spec
says the engine is a Rust crate linked in-process, read the migration doc
instead for the current architecture; this spec's product/schema/behavior
decisions (the tier system, scoring, panels, etc.) are unaffected and
still authoritative.

---

## 1. What this is

Tidepool is a desktop application (macOS and Windows) that watches how a
person actually works — across browser tabs and running applications — and
keeps their machine organized around it.

**The one-line positioning, use this exact framing everywhere in the product,
onboarding copy, and code comments:**

> Other tools organize what's on your screen. Tidepool learns how you work
> and organizes around that.

**What "learns" means, precisely** (this matters, get it right in any
user-facing copy or documentation):

- It is **not** trained on user behavior in the ML sense. No fine-tuning, no
  per-user model weights.
- A general on-device model (Chrome's Prompt API / Gemini Nano) does cluster
  naming only.
- The personalization comes from **deterministic rules derived from
  corrections** — when a user drags a tab out of a group, that becomes a
  rule, not a training example.
- This means: it works from the first correction (not after hundreds of
  examples), every decision is explainable in one sentence, and it's
  debuggable.
- Say "it runs on your behavior and learns your preferences from how you
  correct it." Never say "trained on behavioral data."

### Why it's an application, not a browser extension

No OS exposes browser tabs to outside software — there is no API for it. So
a browser extension is *required*, but it exists purely as a **sensor and
actuator with no UI of its own**, analogous to a printer driver. It:

- reads tab events and reports them to the native app
- executes grouping/closing commands the native app decides on
- has no interface the user ever opens directly

**All UI, all storage, all decision-making logic lives in the native
application.** The application installs the browser extension itself during
onboarding — it is never listed in / installed from a browser's extension
store as a standalone product.

---

## 2. Repo layout

```
tidepool/
  engine/          # Rust crate — graph, decay scoring, clustering, sessions, rules
                   # (superseded: now Python, see docs/MIGRATION-python-engine.md)
  extension/       # TypeScript, Manifest V3, Chromium-based browsers
  app/             # Tauri v2 shell — native messaging bridge, OS integrations, UI host
  SPEC.md          # this file
```

Three independently ownable pieces, matching a 3-person split if the team
grows: engine, extension+bridge, native/app-layer. Keep the extension thin —
all real logic lives in `engine/`, called from `app/`. This is what lets
Firefox/Safari support later mean "write a new sensor," not "build a second
product."

---

## 3. Platform and scope for v1

**Confirmed, do not revisit without discussion:**

- macOS **and** Windows are both in scope for v1 (browser-only v1 was
  explicitly rejected — the machine layer is non-negotiable).
- Mac-first development is fine operationally (dogfooding), but Windows
  parity is a v1 requirement, not deferred.
- Chromium-family browsers only for the extension (Chrome, Edge, Brave,
  Opera, Vivaldi share one Manifest V3 codebase — ~80%+ of desktop browser
  share). Firefox and Safari are out of scope, cheap to add later.
- Local-only storage, **no server, no accounts** in v1. Everything in SQLite
  on the user's machine. This is both a cost decision and the entire privacy
  pitch ("nothing leaves your machine").

**OPEN**: no fixed ship date. Build v1 to the full spec below — do not trim
scope to fit a time window. Sequencing (§14) is about what order things get
built in so early decisions don't get invalidated later, not about hitting
a deadline. Take the time the full feature set actually needs, including
the UI direction in §6.3.

---

## 4. Data model

One SQLite file per profile (profiles exist from day one, no account system
needed to have separate profiles — see §10).

- macOS: `~/Library/Application Support/Tidepool/`
- Windows: `%APPDATA%\Tidepool\`

### 4.1 Schema

```sql
CREATE TABLE profiles (
  id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL
);

-- Stable identity for a tab, app, or file across time.
-- Separate from `events` so a URL visited 400 times is one row here,
-- not 400 duplicated title strings.
CREATE TABLE targets (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  kind TEXT NOT NULL,                 -- 'tab' | 'app' | 'file'
  url_hash TEXT,                      -- sha256 of normalized URL, tabs only
  domain TEXT,                        -- tabs only
  app_bundle_id TEXT,                 -- apps only, e.g. com.jetbrains.intellij
  file_path_hash TEXT,                -- sha256 of absolute path, files only — hash, not raw path, at rest
  owning_app_bundle_id TEXT,          -- files only — which app had it open, e.g. Word had thesis.docx open
  title TEXT NOT NULL,
  pinned INTEGER NOT NULL DEFAULT 0,          -- Tier 0 signal, see §5.1
  manually_grouped INTEGER NOT NULL DEFAULT 0, -- Tier 0 signal
  bookmarked INTEGER NOT NULL DEFAULT 0,
  group_id TEXT,
  window_bounds TEXT,                 -- JSON {x,y,w,h,monitor}, last known position — see §10.1
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL
);
CREATE INDEX idx_targets_profile ON targets(profile_id);
CREATE UNIQUE INDEX idx_targets_url ON targets(profile_id, url_hash) WHERE kind = 'tab';
CREATE UNIQUE INDEX idx_targets_app ON targets(profile_id, app_bundle_id) WHERE kind = 'app';
CREATE UNIQUE INDEX idx_targets_file ON targets(profile_id, file_path_hash) WHERE kind = 'file';

-- Every focus event. The raw signal everything else derives from.
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  target_id TEXT NOT NULL REFERENCES targets(id),
  kind TEXT NOT NULL,                 -- 'focus' | 'idle' | 'close' | 'reopen'
  ts INTEGER NOT NULL,
  duration_ms INTEGER
);
CREATE INDEX idx_events_profile_ts ON events(profile_id, ts);

-- Co-occurrence graph. One row per unordered pair. Updated incrementally —
-- never recompute the whole graph, bump one row per tab switch.
CREATE TABLE edges (
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  a_id TEXT NOT NULL,
  b_id TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 0,
  last_reinforced INTEGER NOT NULL,
  PRIMARY KEY (profile_id, a_id, b_id)
);

-- Bounded blocks of activity. What the "Back" panel reads from.
-- A session = a dense cluster of activity bounded by a time gap.
-- Created automatically, never by explicit user save.
CREATE TABLE sessions (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  started_at INTEGER NOT NULL,
  ended_at INTEGER,
  label TEXT,                         -- auto-generated from contents
  window_id TEXT
);
CREATE TABLE session_members (
  session_id TEXT NOT NULL REFERENCES sessions(id),
  target_id TEXT NOT NULL REFERENCES targets(id),
  focus_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (session_id, target_id)
);

-- Learned rules from corrections. Tier 1 (see §5.1). Deterministic,
-- not model weights.
CREATE TABLE rules (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  kind TEXT NOT NULL,                 -- 'domain_group' | 'keep_separate' | 'never_close' | 'group_order'
  pattern TEXT NOT NULL,
  action TEXT NOT NULL,
  source TEXT NOT NULL,               -- 'correction' | 'explicit_preference'
  created_at INTEGER NOT NULL
);

-- Observation queue entries (see §8). Every observation is created here
-- regardless of whether it also gets pushed as a real notification —
-- `channel` and `pushed_at` track the notification path separately so the
-- in-app queue is always the full record even when push is rate-limited
-- or the type is disabled.
CREATE TABLE observations (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  kind TEXT NOT NULL,                 -- 'reopen_bookmark_offer' | 'context_split' | 'idle_cost' | 'dead_group_digest' | ...
  payload TEXT NOT NULL,              -- JSON
  created_at INTEGER NOT NULL,
  resolved_at INTEGER,
  resolution TEXT,                    -- 'accepted' | 'declined' | null
  channel TEXT NOT NULL DEFAULT 'queue', -- 'queue' | 'queue_and_push'
  pushed_at INTEGER                   -- null if never actually sent as a push (e.g. rate-limited)
);

-- Per-profile notification settings — default set intentionally
-- conservative (§8). One row per (profile, observation kind).
CREATE TABLE notification_settings (
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  kind TEXT NOT NULL,
  push_enabled INTEGER NOT NULL DEFAULT 0,   -- 1 only for the launch defaults, see §8
  PRIMARY KEY (profile_id, kind)
);
CREATE TABLE notification_rate_limit (
  profile_id TEXT PRIMARY KEY REFERENCES profiles(id),
  max_per_day INTEGER NOT NULL DEFAULT 2
);
```

### 4.2 Growth management — build this from the start, not later

Behavioral logging generates thousands of `events` rows per day for an
active user. Do **not** let this file grow unbounded.

- Keep raw `events` for **30 days**.
- Roll anything older into daily aggregates per `target_id` (focus seconds,
  visit count) and delete the raw rows.
- `edges` never needs rolling up — it's already an aggregate, and decay
  naturally shrinks stale weights toward irrelevance.
- `sessions` / `session_members` are kept indefinitely (this is the product);
  the raw `events` behind an old session can be dropped once rolled up.

Build the rollup job in week 1 alongside the schema, not as a later
optimization pass — retrofitting this after the file has grown is much more
painful than including it from the start.

**OPEN**: whether to encrypt the SQLite file at rest (e.g. via SQLCipher).
Leaning yes given the product's entire premise is behavioral surveillance of
the user's own machine, but this adds debugging friction. Decide before
shipping v1, doesn't block early development.

---

## 5. The engine (`engine/` — originally specced as a Rust crate, now Python; see docs/MIGRATION-python-engine.md)

One scoring system underlies both the browser and application surfaces —
build it unified from day one, not as two graphs merged later.

### 5.1 Tier system for tab/group placement

Four tiers, cheapest and most authoritative first. **A lower tier never
overrides a higher one.**

| Tier | What | Cost | Notes |
|---|---|---|---|
| 0 | Explicit user signals: pinned, manually grouped, bookmarked | free | Never overridden by anything, ever. See §5.5 — this exists because the closest competitor (Tab Manager AI) moved a pinned tab into a group during testing. |
| 1 | Domain rules + learned rules from corrections | free, instant | Handles the boring majority. |
| 2 | Co-occurrence graph + on-device embeddings | ~50ms/tab warm (measured) | Cached per URL, pay once. |
| 3 | One on-device LLM call, naming only | ~4.8s measured, once per run | Never called per-tab. Only for naming clusters. |

### 5.2 Co-occurrence graph

- Nodes = targets (tabs, apps, and files — one graph, not separate graphs
  merged later).
- Edge weight = frequency of switching between two targets within a short
  time window, reinforced on each occurrence, decayed over time.
- **This is the core differentiator.** Every competitor groups by page
  title/content. Tidepool groups by what the user actually switches between.
  Concretely: a work inbox and a personal social feed both "contain
  messages" and get merged by every title-based classifier tested — Tidepool
  should NOT merge them, because the user doesn't switch between them.

### 5.3 Decay and reinforcement scoring

- **Decay**: interest score falls off exponentially with time since last
  focus. Formula: **OPEN** — pick something simple to start
  (`score = base * e^(-λt)`) and tune λ empirically once real usage data
  exists. Don't over-engineer this before there's data to tune against.
- **Reinforcement**: revisits push score back up, weighted by focus duration
  (a 4-hour focus session reinforces more than a 3-second glance).
- **Spreading activation**: related nodes (high edge weight) raise each
  other's scores. Opening one tab in an active cluster lifts the rest of
  that cluster's scores too.
- Every recommendation must be explainable in one sentence from these
  numbers — e.g. "no focus in 11 days, no co-occurrence with your active
  cluster." This is a design constraint, not a nice-to-have: the first time
  Tidepool tells someone to close something they needed, they'll want to
  know why, and a black box can't answer.

### 5.4 Group maintenance — three distinct operations, not one

Every competitor tested creates groups once and never revisits them, which
is why groups drift. Organize must perform three operations on **existing**
groups every run, not just on ungrouped tabs:

1. **Eviction** — a tab sitting in a group it doesn't belong to (weak edge
   weight to its own group, strong weight elsewhere). High confidence
   threshold required — evicting wrongly is more disruptive than a bad
   initial placement.
2. **Relocation** — an evicted tab gets moved to the group it actually
   belongs to, rather than being orphaned.
3. **Dead weight flagging** — a tab that belongs in its group fine, but has
   decayed (unused for N days) while the rest of the group is still active.
   This is a *closure recommendation* (goes to the rundown, needs consent),
   not an automatic action.

Membership decision: for each tab, compare its edge weight to the rest of
its current group vs. every other group. Weak-at-home + strong-elsewhere →
relocation candidate. Weak everywhere → refile from scratch via Tier 1/2/3.

**Anything Tier 0 (user-placed) never moves, regardless of graph signal.**

Every move made during organize gets reported as a line in the rundown —
nothing happens invisibly.

### 5.5 Tab-level decay (not just group-level)

Two levels of "you're done with this," not one:

1. Groups you've stopped using entirely (existing plan).
2. **Dead tabs inside groups you're still actively using** — e.g. a
   9-tab group where 4 haven't been touched in 2 weeks. This is arguably
   more valuable than #1 because it's friction hit daily, not clutter off
   to the side.

### 5.6 Group ordering (learned, not manual)

The closest competitor requires manually dragging groups into a preferred
order every time. Tidepool orders groups automatically:

- Most recently focused group → leftmost.
- Stable/inactive groups don't shuffle position on every run (preserves
  spatial muscle memory — this was explicitly identified as a risk to avoid:
  users reach for things by position without reading labels).
- Manually repositioned groups are Tier 0 — never auto-reordered again.
- Decaying groups drift toward the end/right over time.
- **This is learned**: if a user manually drags a group's position twice,
  that becomes a rule (same mechanism as tab-placement corrections).

### 5.7 Bookmarks as decay-scored data, not a separate feature

A bookmark is a tab the user decided to keep — same object, scored and
clustered identically, belongs to sessions the same way. Do not build a
separate bookmark subsystem.

- **In scope for v1**: rank existing browser bookmarks by decay (last
  opened, frequency). "340 of your 400 bookmarks haven't been opened since
  [date]; these 12 you actually return to." No competitor does this because
  none of them watch behavior.
- **Explicitly out of scope**: aggregating saves across social platforms
  (Instagram, TikTok, etc.). Instagram doesn't expose saved collections via
  API; TikTok has no favorites endpoint. This would ship broken for the two
  platforms people care about most. Don't build it.
- **Reopen → bookmark offer** (see §8.2) is the mechanism that actually
  populates useful bookmarks over time, rather than requiring the user to
  bookmark proactively.

---

## 6. The three panels

One application, three views, same underlying graph read three ways.

| Panel | Answers | Reads |
|---|---|---|
| **Now** | What's open right now | Current tabs + apps, organize button, the rundown (dead groups, dead tabs, resource cost, evictions made) |
| **You** | What do I actually pay attention to | Aggregated focus time over the week, opened-and-abandoned, most-reopened, one computed contrast line |
| **Back** | What was I doing, get me back | Session library — auto-created sessions, one-click restore, decay-ranked bookmarks live here too |

### 6.1 Layout — ship both, as a user setting

- **Default on first launch**: single window, three panels arranged side by
  side (not stacked/scrolling — see §6.2 competitive note on why).
- **Detach**: each panel can be popped into its own independent floating OS
  window via a menu action. Once detached it stays detached and remembers
  its position across monitors/restarts.
- Detaching a panel is also how a user "removes" a panel from their life —
  e.g. someone who only wants organizing detaches then closes You and Back
  permanently.
- Both layouts render the exact same components — this is a container
  choice, not a UI rebuild. Build panels as independent, layout-agnostic
  components from the start.
- Tabs and apps appear in **one combined list** in Now (not separate
  sections) — splitting them would contradict the core thesis that they're
  one working context.

### 6.2 Why this matters (context for implementation, not just product)

The closest tested competitor (Tab Manager AI) puts everything in one
scrolling panel with no hierarchy, requiring scrolling to reach secondary
features. Three named views with a visible primary action each — no
scrolling to reach it — is table stakes for feeling designed rather than
bolted together. "Back" existing at all, visible in the UI from first
launch, is a statement: it tells the user this thing has memory before they
read any marketing copy.

---

### 6.3 Visual design direction — futuristic, simplistic, not decorative

This has not been designed yet in detail and needs real design work before
UI implementation starts, but the direction is decided: **futuristic and
simplistic at once, not futuristic-via-clutter.** Concretely, that means the
interface earns a high-tech feel from precision, motion, and restraint, not
from glow effects, gradients stacked on gradients, or dense dashboards. A
single thin line doing exactly one job reads as more advanced than ten
decorative ones.

**Brand anchors already chosen, build from these rather than starting
from a blank slate:**

- **Mark**: the "signal rings" concept — a center dot with broken
  concentric rings, evoking continuous sensing/detection. This was chosen
  over a literal wave/droplet mark specifically because it represents what
  the product *does* (watches, detects) rather than a literal illustration
  of the name.
- **Accent color**: teal (`#2F8A93` light / `#63B4BC` dark), used sparingly
  as the single accent against near-black/near-white and gray — not a full
  palette. One accent color used consistently reads as more deliberate than
  several.
- **Dark as the default surface**, not merely supported. The brief and all
  product mockups were built dark-first (`#0E1113` background,
  `#E9ECEB` ink), with light mode as the explicit opt-in rather than the
  default — this should carry into the actual app, not just marketing
  material. Follow the OS theme setting rather than forcing dark always,
  but the *designed* experience is the dark one.
- **Line weight over fill.** The logo, the diagrams, and every mockup
  produced during planning used thin strokes (0.5–1.5px equivalents) and
  open shapes rather than solid fills wherever possible. Carry this into
  UI chrome — hairline borders instead of heavy card shadows, thin dividers
  instead of background color blocks to separate sections.

**Specific direction for the three panels (§6):**

- No decorative iconography. Where an icon is needed, prefer the thin
  outline style consistent with the mark, not filled/solid icon sets.
- Numbers and states (resource cost, decay age, reopen counts — §8.1, §5.5)
  should read as data, not as illustration: monospaced or tabular figures
  for anything numeric, so the "this is a fact, not an opinion" quality
  called out in §8.1 is reinforced visually, not just in copy.
- Motion should be minimal and purposeful: a group fading toward the
  "decayed" end of its row as its score drops, a session card's restore
  button appearing with a brief, subtle transition — not persistent
  ambient animation. Futuristic through precision of timing, not through
  constant movement.
- The single-window and detached-panel layouts (§6.1) should look like the
  same product at two different densities, not two different products —
  shared spacing scale, shared type scale, shared component styling
  regardless of container.

**What "simplistic" rules out, explicitly:** dense multi-column dashboards,
more than one accent color competing for attention, drop shadows or glow
effects standing in for hierarchy that spacing and type weight should be
doing instead, and any screen that requires scrolling to reach its primary
action (already a stated requirement in §6, restated here because it's a
visual design constraint as much as an information-architecture one).

**OPEN**: full design system (exact type scale, spacing scale, component
library) is not specified here and should be built out as an actual design
pass before or alongside early UI implementation — treat the above as
direction and constraints for that pass, not a substitute for it.

---

## 7. Native messaging bridge (extension ↔ app)

Newline-delimited JSON over stdio. Keep the extension "dumb" — it reports
events and executes plans, it never makes decisions.

```jsonc
// Extension → App
{ "type": "event", "kind": "focus", "target": { "kind": "tab", "url": "...", "title": "...", "pinned": false }, "ts": 1234567890 }
{ "type": "event", "kind": "close", "target_id": "...", "ts": 1234567890 }
{ "type": "request_organize" }
{ "type": "correction", "action": "moved_tab", "target_id": "...", "from_group": "...", "to_group": "..." }

// App → Extension
{ "type": "organize_plan", "groups": [ { "id": "...", "name": "...", "tab_ids": ["..."], "color": "..." } ], "evictions": [ { "target_id": "...", "from": "...", "to": "..." } ] }
{ "type": "close_tabs", "target_ids": ["..."] }
{ "type": "ack" }
```

**OPEN**: exact field names/shapes above are a starting proposal, refine
during implementation as real Chrome extension API constraints (e.g.
`chrome.tabGroups`) become concrete. The principle to preserve — extension
never decides, only reports and executes — is not open.

---

## 8. Observations (proactive layer)

Everything the engine notices lands in an in-app queue (the `observations`
table, §4.1) **and** can surface as a real OS notification in v1. Real
notifications were originally sequenced to v1.1, gated on seeing which
observation types people actually acted on versus ignored in the passive
queue first. That data-driven gating is gone now — notifications ship in
v1 — so the risk it was managing (an app whose entire pitch is "it watches
everything" burning trust with an early wrong or naggy alert) has to be
handled by design constraints instead of by waiting. Both routes exist:
build the queue and the notification path as the same event, not two
systems.

**Guardrails that replace the delay, not optional polish:**

- **Conservative default notification set at launch**, everything else
  starts as in-app-queue-only until the user opts in. Only enable push by
  default for the two types with the least room to be wrong or annoying:
  the reopen→bookmark offer (§8.2, factual and self-evidently useful the
  moment it's right) and context-split detection (§8.3, rare — realistically
  fires once every week or two at most, so no fatigue risk from frequency
  alone).
- **The dead-group/dead-tab rundown (§5.4, §5.5) does not push daily.** This
  is the type most likely to feel like nagging if it interrupts — "you have
  stale tabs" every day is the exact failure mode that gets screen-time
  apps uninstalled. It surfaces in-app immediately (opened whenever the user
  opens Now) and, if pushed at all, batches into at most one digest per
  week, not a running stream of individual pings.
- **A hard global rate limit**, defaulted low (e.g. no more than 1–2
  notifications/day total across all types) and user-adjustable, not just a
  per-type limit — the failure mode is cumulative noise, not any single
  type misbehaving.
- **Every type individually toggleable off, permanently, in one action**,
  discoverable from the notification itself, not buried three settings
  screens deep.
- **Framing rule for all notification copy, no exceptions**: observations,
  never instructions. "You have 6 tabs open on flights to Denver" is fine.
  "You should book the flight" is not. This rule already existed for the
  in-app queue — it now applies with more force, because a push notification
  is a bigger interruption than a queue item someone opens on their own.

### 8.1 Resource cost (memory/CPU/battery)

Turns a judgment call ("you haven't touched this in 11 days") into a fact
("idle 4h, 2.1GB, 12% CPU"). This is also the single clearest proof the
machine layer exists — a browser extension cannot produce this sentence.

- **Applications**: real numbers, read directly from OS-level process info
  (both platforms have APIs for this — implementation detail for `app/`).
- **Tabs**: do **not** fake per-tab memory precision. Chrome doesn't expose
  this to extensions reliably, and Chrome already discards background tabs
  on its own, so a "heavy-looking" tab is often already costing near zero.
  Report browser-aggregate memory + cheap flags (playing media, active
  websocket) instead of a fabricated per-tab byte count.
- **Battery**: relative language only ("among your highest energy users"),
  not absolute claims ("costing you 47 minutes") — the latter needs
  elevated permissions to actually prove and will get fact-checked against
  Activity Monitor/Task Manager.
- Resource cost is shown beside age in the Now rundown and **factors into
  sort order** — idle+expensive outranks idle+free.

### 8.2 Reopen → bookmark offer

The first observation type most likely to prove itself within days of
install (everything else needs weeks of accumulated history — this is the
answer to "our differentiators are invisible on day one").

Trigger condition (all four, not just high reopen count — a naive
reopen-count-only trigger fires constantly and wrongly on things like an
inbox):

1. High reopen count over a meaningful span.
2. **Low** co-occurrence with the user's regular clusters (i.e. not part of
   daily routine — this is what filters out things like an inbox or a
   calendar).
3. Irregular spacing between opens (daily tools have rhythm; things you
   keep hunting for don't).
4. Not already bookmarked.

On accept: bookmark it and file it into the browser bookmark folder
matching the cluster it co-occurs with most (not the root bookmark bar).
On decline: this is a correction — feed it back into the rule system so
the threshold adjusts for similar future cases.

### 8.3 Context split detection

Detects two dense, near-disconnected clusters in the graph (e.g. work vs.
personal browsing that almost never intersect) and surfaces a suggestion:
"Your browsing splits into two clusters that almost never touch. Separate
them?"

- **v1 execution**: separate browser **windows** (buildable today via
  `chrome.windows` + moving tab groups).
- **v1.1**: actual Chrome profile separation via the native app launching
  Chrome with `--profile-directory` (extensions cannot create OS-level
  browser profiles — no API for it).
- Fire conservatively: require a real threshold sustained over roughly a
  week, not a one-off pattern. Suggest once; if declined, don't re-suggest.

### 8.4 The learned-about-you ledger

A first-class screen (not buried in settings) listing everything the system
has inferred/learned about the user's preferences in plain language, each
line individually deletable. This is the single most persuasive artifact in
the product — it turns an unfalsifiable claim ("it personalizes to you")
into something provable in three seconds. It also solves the trust problem
of silent learning: invisible effects from silent learning are the worst
class of bug; a visible, editable ledger turns the same mechanism into a
trust feature.

---

## 9. The machine layer (application surface)

Ships with **real write actions in v1** — this was explicitly decided
against a more conservative read-only-first approach, because a read-only
rundown with no action ("IntelliJ idle 4h") is just a nag with no payoff.

### 9.1 In scope for v1

- **Application observation**: continuous — what's open, focused, idle.
  Feeds the same engine/graph as tabs, so sessions include applications, not
  just browser tabs.
- **Dock (macOS) / taskbar (Windows) reordering**: fully reversible, same
  decay-based sort as tab groups. Manually-positioned items are Tier 0 and
  never auto-moved.
- **Quitting idle applications — allowlisted**: user explicitly picks, once
  during setup, which applications are quittable (e.g. Spotify, Slack).
  Anything not on the allowlist is never touched.
- **Always request a graceful quit, never force-quit.** This is the
  detail that makes the whole layer safe — a graceful quit lets the
  application itself prompt to save unsaved work; a force-quit can destroy
  it. This is a hard requirement, not a nice-to-have.

### 9.2 Explicitly NOT in scope for v1

- **Desktop file and folder decluttering** — actively organizing, ranking,
  or cleaning up files sitting in Finder/File Explorer (the loose
  screenshots-on-desktop-background problem). This is a different job from
  file *tracking* (§10.1, which is in v1) — decluttering means scanning and
  judging the filesystem broadly, which needs full filesystem permissions
  beyond what v1 already requests, and doesn't tie into session capture the
  way tracking open documents does. This is Sparkle/Declutr's problem, not
  Tidepool's v1 problem.
  **Time permitting, this is wanted eventually** (see §12.1) — not a
  rejected idea, just not a v1 dependency the way tracking is.

---

## 10. Sessions — capture and restore

The reason the application layer belongs in v1 at all, not deferred: a
"working context" that's tabs-only is a materially weaker product than one
that knows the editor and terminal were part of it too.

- A session = a dense, bounded cluster of activity (tabs + apps + files
  focused together within a time window), auto-detected by a gap in
  activity — the user never presses "save."
- Session naming: auto-generated from contents (same Tier 3 LLM call used
  for group naming).
- **Restore**: reopens the tabs (in their original groups), relaunches the
  associated applications, reopens the files that were part of the session
  (in the app that had them open — see §10.1), and restores window layout
  (see §10.2). This is the flagship differentiator — no competitor captures
  sessions passively; the ones with "session saving" all require a manual
  save action.
- **Log at session-level granularity from the first commit**, whether or
  not the restore UI ships in the very first internal build. This data
  cannot be backfilled — if it's not logged from day one, a year from now
  there's no way to reconstruct it. This is one of the cheapest, highest-
  leverage decisions in the whole spec: make sure `events`, `sessions`, and
  `session_members` are all wired up before any UI work happens.

### 10.1 File tracking as a session signal — in scope for v1

This is narrower and cheaper than general desktop file organization (see
§12.1) and was pulled into v1 for that reason. The ask is not "scan the
filesystem," it's "know which documents were open as part of this session,
so restore can bring them back too."

- Add a `file` target kind (done in §4.1) alongside `tab` and `app`.
- On supported platforms/apps, read which document is currently open in an
  observed application (e.g. via the Accessibility API on macOS, or asking
  the app directly where it exposes this) and log it as a `file` target,
  joined into `session_members` exactly like tabs and apps already are.
- **This is best-effort, not universal — say so honestly in any UI or
  onboarding copy.** VS Code, Word, and most PDF readers expose their open
  document cleanly. A lot of consumer apps don't expose this through
  accessibility APIs at all. Restore should silently skip what it can't
  detect rather than promising complete coverage it can't deliver.
- **Permission note**: this uses the accessibility permission already being
  requested for application observation — it is not a separate filesystem
  access grant, and does not add a new step to onboarding.
- On restore, if some files can't be reopened automatically, this is a
  natural place to use the observation-queue consent pattern already used
  elsewhere in the product — e.g. "reopen these 3 files too?" — rather than
  either silently failing or auto-opening without asking.

### 10.2 Window layout as part of restore — in scope for v1

Pulled forward from v1.1 alongside file tracking, since it's captured at
the same moment and by the same mechanism (both are properties of "what was
open and how it was arranged" during a session).

- Track window bounds and monitor per target at time of capture
  (`window_bounds` column, §4.1).
- Restore should reproduce the arrangement, including split-screen layouts,
  where the OS/app supports programmatic window placement — not just reopen
  the right things, but put them roughly where they were.
- If the original monitor configuration isn't available at restore time
  (e.g. restoring on a laptop screen after the session was captured on a
  docked multi-monitor setup), fall back gracefully rather than failing —
  pick a reasonable default arrangement instead of erroring.

---

## 11. Profiles

- Local profiles exist from day one (`profiles` table above) — this is
  **not** the same thing as user accounts/login. It's namespacing.
- Every table above is namespaced by `profile_id` from the first migration,
  specifically so that adding real accounts/sync later (see §12) is "a sync
  layer on top," not a schema rewrite.
- v1 does not need a profile *switcher* UI necessarily — but the schema
  must support multiple profiles per install regardless.

---

## 12. Explicitly deferred (v1.1 / v2 / later) — do not build now

Listed here so it's clear these were discussed and intentionally deferred,
not forgotten:

### 12.1 Desktop file and folder decluttering — wanted, not scheduled

Distinct from file *tracking* (§10.1, in v1). This is the broader "organize
what's sitting on my desktop and in my folders" idea — same category of
problem Sparkle/Declutr solve today, applied through Tidepool's
behavioral-decay engine instead of static rules.

**Explicitly confirmed as wanted eventually, time permitting** — this is
not a rejected scope cut, it's a real goal without a committed date. Build
it once v1 has shipped and the application has already earned enough trust
that a third major permission ask (full filesystem access, beyond
accessibility + automation) doesn't sink onboarding. Revisit after v1
ships and there's a read on how the existing permission asks are landing
with real users.

### 12.2 Other deferred items

- **Real Chrome profile creation** for context-split (v1.1) — needs the
  native app launching Chrome with a profile flag.
- **Files/terminal state as a session-enriching signal**: document tracking
  (§10.1) and window layout (§10.2) moved **into v1**. Terminal working
  directory as a signal remains deferred to v1.1 — it's a strong signal for
  a technical user but wasn't part of the file-tracking scope pulled
  forward, and needs its own design pass (shell integration, not
  accessibility APIs).
- **Calendar overlay, for session naming only, not event reading** (later).
- **The team tier** (v2, real second build) — same engine, rolled-up view
  of what a team is collectively working on. Needs a server, accounts, and
  a permission model that does **not** exist in v1. This is the identified
  path to venture-scale economics (the consumer product alone is
  realistically an indie-scale business, per competitive research). Critical
  architectural requirement to keep this viable later: entity-tag session
  data (domains, repo paths, app identities), not just display labels — this
  is what lets two people's sessions later be recognized as "the same work."
  And the privacy model for team must be architectural, not policy: only
  derived cluster identities roll up ("3 people are on the auth migration"),
  never raw individual activity.
- **Accounts and sync** — schema is namespaced for it now, but no server
  until there's a concrete reason to build one.
- **Cross-platform bookmark aggregation** (social platforms) — API-blocked,
  not worth revisiting unless platform APIs change.
- **Any actual ML training** — no training data exists until there are real
  users; don't build infrastructure for this speculatively.

---

## 13. Competitive grounding (why these decisions were made)

Tested directly, not just researched, against **Tab Manager AI** (closest
competitor — Chrome extension, button-triggered grouping, explicitly
advertises that it does *not* monitor browsing activity as a privacy
feature) and researched against SupaSidebar, Tab Space, Tab Folio, TabHub,
Sparkle.

Findings that directly shaped this spec:

- Tab Manager AI moved a **pinned tab** into a group during testing → Tier 0
  (§5.1) exists because of this. Pinning is the strongest signal a user can
  send and it was ignored completely by a title-only classifier.
- It has **no time dimension anywhere** — pure current-state snapshot →
  motivates the entire decay/rundown/Back-panel system.
- It has **no way to give it input** beyond accept/undo → motivates the
  preferences field and the correction-becomes-rule mechanism.
- It groups once and never revisits groups → motivates §5.4 (group
  maintenance as three ongoing operations, not one-time creation).
- It requires manual group reordering → motivates §5.6.
- Chrome itself has `tab-strip-declutter`, `organizer-panel`, and
  `glic-tab-groups` flags present but **unshipped** as of testing (Sept
  2026) — confirms there's a real window, but it's temporary, which is why
  the moat argument rests on accumulated behavioral history (something a
  competitor can't retroactively add) rather than on feature novelty alone.

---

## 14. Build order (suggested, adjust based on actual team composition)

This is a dependency ordering, not a schedule — no deadline is attached to
any step. The reasoning for the order: some pieces (behavioral logging)
lose value permanently for every day they're not running, so they come
first regardless of how much total time the project has. Others (UI
polish, the design pass in §6.3) benefit from waiting until there's real
data and a stable engine underneath them, so they come later even though
there's no rush forcing that order.


1. **Schema + rollup job + native messaging bridge skeleton** — no UI. Goal:
   prove an event can flow from extension → bridge → SQLite write. This is
   the most important early milestone because behavioral logging is the
   moat and every day without it running is unrecoverable data.
2. **App-side sensor** (application focus/idle observation) — has zero
   dependency on the extension, can be built and logging in parallel with
   step 1.
3. **Engine**: co-occurrence graph, decay scoring, clustering, Tier 0–3
   pipeline, group maintenance logic — built and tested against real data
   already logged in steps 1–2, not synthetic fixtures.
4. **Actions**: grouping execution, group maintenance, consented closing,
   dock reordering, allowlisted graceful quit, session capture + restore.
5. **UI**: three panels, single-window layout first, then detach-to-window,
   onboarding/permissions flow, observation queue, the ledger. Do the
   actual design pass (§6.3 — type scale, spacing, component details) as
   its own step here, not improvised inline while wiring up screens.
6. **Install flow**: code signing, notarization (macOS), permission request
   sequencing — budget real time for this, it's tedious and always takes
   longer than expected. Aim to make the app demonstrably useful (e.g. show
   application-layer insights) *before* requesting browser/accessibility
   permissions, to reduce onboarding drop-off.

---

## 15. Naming

Product name: **Tidepool**. Chosen because a tidepool is specifically the
kind of water that sorts and clears itself out on its own cycle — matches
the "organizes itself" thesis — and the name says nothing about tabs
specifically, so it doesn't become stale once the machine layer and team
tier exist. Domain/trademark/app-store-name availability not yet checked —
do that before public launch.
