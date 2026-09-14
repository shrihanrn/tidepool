# Tidepool — Cofounder Setup Instructions (Windows)

If you're reading this, welcome to Tidepool. This document is meant to be handed
directly to Claude (in Claude Code, on your desktop) so it can get your machine set
up from scratch. You don't need any coding experience — just follow the steps
below, and let Claude do the work.

This is the Windows version. There's also
[`COFOUNDER_SETUP.md`](COFOUNDER_SETUP.md) for macOS — same steps, different
tools underneath, since Tidepool ships on both platforms in v1.

---

## Step 0: How to use this document

1. Open Claude Code on your desktop (the app, or the VS Code extension — either works).
2. Paste this entire document into the chat as your first message.
3. Add one line at the top: **"Please follow these setup instructions for me, one step at a time, checking in before anything risky."**
4. Let Claude run the commands. It will ask you before doing anything that could overwrite files or install things system-wide — just say yes when it looks reasonable.

---

## Step 1: Clone the repository

Ask Claude to run (in PowerShell):

```powershell
cd ~\Desktop
git clone https://github.com/shrihanrn/tidepool.git
```

This downloads the project into `~\Desktop\tidepool`. Everything else happens
inside that folder.

If `git` isn't recognized, install it first — either via
`winget install Git.Git` or from https://git-scm.com/download/win — then
restart your terminal and try again.

---

## Step 2: Read the project context first

Before writing or changing anything, Claude should read:

- `docs/tidepool-cofounder-brief.pdf` — the product brief (what we're building and why)
- `docs/SPEC.md` — the technical spec

Tell Claude: **"Read the brief and spec in the docs folder before doing anything else, so you understand the product."**

There's also a `CLAUDE.md` file at the repo root — you don't need to read
it yourself, Claude Code loads it automatically at the start of every
session in this repo. It's orientation notes for Claude (architecture
decisions, where things live, current build status), kept up to date as
the project grows.

---

## Step 3: Install the required tools

Tidepool has three parts, each needing different tools. Ask Claude to check what's
already installed, and install anything missing.

### winget (Windows's built-in package manager)

Windows 10 (recent updates) and Windows 11 already have this. Check with:
```powershell
winget --version
```
If that fails, install "App Installer" from the Microsoft Store, then retry.

### Rust (for the Tauri app's backend and the extension-facing relay binary)
```powershell
winget install Rustlang.Rustup
```
Restart your terminal after this so `cargo` is available, or ask Claude to
open a fresh terminal.

### Node.js and npm (for the Tauri app's frontend)
```powershell
winget install OpenJS.NodeJS.LTS
```

### Python 3.10+ (for the engine — schema, storage, scoring)
```powershell
winget install Python.Python.3.12
```
The engine has zero runtime dependencies beyond Python's standard library
— no separate package manager setup needed just to run it.

### Microsoft C++ Build Tools (needed by Rust/Tauri to link on Windows)

This is the Windows equivalent of Xcode Command Line Tools on Mac — Rust
needs a linker, and Tauri needs it too.

1. Download "Build Tools for Visual Studio" from
   https://visualstudio.microsoft.com/visual-cpp-build-tools/
2. Run the installer. Under **Workloads**, check
   **"Desktop development with C++"**, then click Install.
3. Restart your terminal (a full reboot may be needed the first time).

### WebView2 runtime (what actually renders the app's UI)

Windows 11 and most up-to-date Windows 10 machines already have this
built in. If Tauri complains it's missing, get it from
https://developer.microsoft.com/microsoft-edge/webview2/ (the "Evergreen
Bootstrapper" download).

Ask Claude to verify everything installed correctly:
```powershell
cargo --version
node -v
npm -v
python --version
```

If any of these commands aren't recognized, tell Claude and it will help
troubleshoot (usually it just means restarting the terminal, or that an
install step above needs to be re-run).

---

## Step 4: Install project dependencies

Once the tools above are installed, ask Claude to run:

```powershell
cd ~\Desktop\tidepool\app
npm install
```

This pulls in the frontend dependencies for the Tauri app specifically. It only
needs to be run inside the `app` folder — not the repo root.

---

## Step 5: Verify everything builds

The engine (Python) and the app (Rust) are checked separately.

Ask Claude to set up and test the engine:
```powershell
cd ~\Desktop\tidepool\engine
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest -v
```
This should end with all tests passing (236, as of this writing). The `.venv`
step only needs to happen once — `.venv\Scripts\activate` is what you run
each new terminal session before working in `engine/`.

Ask Claude to confirm the Rust app compiles:
```powershell
cd ~\Desktop\tidepool\app\src-tauri
cargo build
```
This should finish with `Finished` and no errors.

If something fails, paste the error back to Claude — this almost always
means a missing tool from Step 3 (most often the C++ Build Tools workload
for the Rust side).

---

## Step 6: Connect the browser extension to the app (optional for now)

This step is only needed if you want to see real tab-switching data flow
into the local database — it's not required to write code or build the
other pieces. Skip it for now if you just want to get set up and come
back to it later.

Tell Claude: **"Walk me through docs/NATIVE_MESSAGING.md to connect the
extension to the app on my machine, following it step by step in the
order it's written — don't skip ahead."** That document was rewritten
after a previous Windows setup hit a long, confusing debugging session,
and it's now specifically ordered to catch the most common failures
early: it starts by confirming you're actually in Google Chrome and not
Edge (an easy mix-up, since Edge also opens `chrome://extensions` but
checks a completely different location for this), and it tests the
built binary directly — with no browser involved at all — before ever
touching Chrome's registration, so that if something's wrong, you find
out which side of that boundary it's on immediately instead of guessing
from a generic Chrome error later.

**If something doesn't work on the first try, two rules that matter a
lot here:**
1. Have Claude follow the document's steps in order rather than jump to
   whatever seems most likely — most of the time in that earlier
   debugging session was lost to skipping ahead on a hunch.
2. Always paste the actual, literal output of a command or an error
   message here in the chat — not a description or summary of what it
   showed. "It looks fine" and "here's the exact text: ..." can mean very
   different things, and several dead ends earlier came specifically from
   acting on a summary instead of the real text.

This is a manual, per-machine step for everyone on the team right now —
each machine has a different absolute file path for the built binary, so
this can't be done once and shared. (The extension's ID itself is fixed
and the same for everyone, so you won't need to look that part up.)
`SPEC.md` calls for a real installer to automate this eventually; it
doesn't exist yet. **It's also genuinely optional** — if it's not working
after a reasonable attempt, it's fine to set it aside and come back to it
later; it doesn't block anything else in Step 8 below.

---

## Step 7: Set up your editor (VS Code + Claude Code)

1. Install [VS Code](https://code.visualstudio.com/) if you don't have it.
2. Open VS Code, go to Extensions (`Ctrl+Shift+X`), search for **"Claude Code"**, and install the official extension.
3. In VS Code: `File > Open Folder` → select `~\Desktop\tidepool`.
4. Open the Claude Code panel inside VS Code. This gives you the same chat experience, but Claude can now see and edit the project files directly.

Tip: if the side panel feels cramped, you can pop it into its own window —
right-click the Claude Code tab and look for "Move into New Window," or use
`Ctrl+Shift+P` and search "Move Editor into New Window."

---

## Step 8: Confirm you're ready to build

At this point you should have:

- [ ] The repo cloned to `~\Desktop\tidepool`
- [ ] Rust, Node, Python, the C++ Build Tools, and WebView2 installed
- [ ] `npm install` completed in `app\`
- [ ] Engine tests passing (`engine\`, inside its `.venv`)
- [ ] `cargo build` succeeding in `app\src-tauri`
- [ ] The native messaging bridge connected (Step 6) — optional, only if
      you want to see live browser data
- [ ] VS Code open on the project with Claude Code running

Once all of that is true, tell Claude: **"I'm set up — what should we build first?"**
and it can pick up from the current project state — `CLAUDE.md` (loaded
automatically) and `docs/SPEC.md` §14 describe exactly what's built so
far and what's next in the build order.

---

## A note on how to work with Claude here

- You don't need to know how to code. Describe what you want in plain English, and let Claude write it.
- Review what Claude changes before agreeing to anything that pushes to GitHub, deletes files, or installs new system-level tools — it will ask first.
- If something looks wrong when you run the app, just describe what you saw (e.g. "it put my email tab in the wrong group") — that's specific enough for Claude to act on.
- Ask Claude to explain any command before running it if you're unsure what it does.
