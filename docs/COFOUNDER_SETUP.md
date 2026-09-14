# Tidepool — Cofounder Setup Instructions (macOS)

If you're reading this, welcome to Tidepool. This document is meant to be handed
directly to Claude (in Claude Code, on your desktop) so it can get your machine set
up from scratch. You don't need any coding experience — just follow the steps
below, and let Claude do the work.

On Windows? Use [`COFOUNDER_SETUP_WINDOWS.md`](COFOUNDER_SETUP_WINDOWS.md) instead — same steps, different tools underneath.

---

## Step 0: How to use this document

1. Open Claude Code on your desktop (the app, or the VS Code extension — either works).
2. Paste this entire document into the chat as your first message.
3. Add one line at the top: **"Please follow these setup instructions for me, one step at a time, checking in before anything risky."**
4. Let Claude run the commands. It will ask you before doing anything that could overwrite files or install things system-wide — just say yes when it looks reasonable.

---

## Step 1: Clone the repository

Ask Claude to run:

```bash
cd ~/Desktop
git clone https://github.com/shrihanrn/tidepool.git
```

This downloads the project into `~/Desktop/tidepool`. Everything else happens
inside that folder.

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
already installed, and install anything missing:

### Homebrew (macOS package manager — if not already installed)
```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

### Rust (for the Tauri app's backend and the extension-facing relay binary)
```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
```
Restart your terminal after this, or ask Claude to run `source "$HOME/.cargo/env"`.

### Node.js and npm (for the Tauri app's frontend)
```bash
brew install node
```

### Python 3.10+ (for the engine — schema, storage, scoring)
```bash
brew install python3
```
The engine has zero runtime dependencies beyond Python's standard library
— no separate package manager setup needed just to run it.

### Xcode Command Line Tools (macOS build tools, needed by Tauri)
```bash
xcode-select --install
```

Ask Claude to verify everything installed correctly:
```bash
cargo --version
node -v
npm -v
python3 --version
```

If any of these commands say "command not found," tell Claude and it will help
troubleshoot (usually it just means restarting the terminal, or that the install
step above needs to be re-run).

---

## Step 4: Install project dependencies

Once the tools above are installed, ask Claude to run:

```bash
cd ~/Desktop/tidepool/app
npm install
```

This pulls in the frontend dependencies for the Tauri app specifically. It only
needs to be run inside the `app` folder — not the repo root.

---

## Step 5: Verify everything builds

The engine (Python) and the app (Rust) are checked separately.

Ask Claude to set up and test the engine:
```bash
cd ~/Desktop/tidepool/engine
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -v
```
This should end with all tests passing (249, as of this writing). The `.venv`
step only needs to happen once — `source .venv/bin/activate` is what you
run each new terminal session before working in `engine/`.

Ask Claude to confirm the Rust app compiles:
```bash
cd ~/Desktop/tidepool/app/src-tauri
cargo build
```
This should finish with `Finished` and no errors.

If something fails, paste the error back to Claude — this almost always
means a missing tool from Step 3.

---

## Step 6: Connect the browser extension to the app (optional for now)

This step is only needed if you want to see real tab-switching data flow
into the local database — it's not required to write code or build the
other pieces. Skip it for now if you just want to get set up and come
back to it later.

Tell Claude: **"Walk me through docs/NATIVE_MESSAGING.md to connect the
extension to the app on my machine, following it step by step in the
order it's written — don't skip ahead."** That document is ordered
specifically to catch the most common failures early and in isolation —
it tests the built binary directly, with no browser involved, before
ever touching Chrome's registration — so following it in order avoids a
lot of time chasing symptoms that all look the same from Chrome's side.

**If something doesn't work on the first try:** always have Claude paste
the actual, literal output of a command or error message here in the
chat — not a description or summary of what it showed. This has been the
difference between a two-minute fix and a very long debugging session
before.

This is a manual, per-machine step for everyone on the team right now —
each machine has a different absolute file path for the built binary, so
this can't be done once and shared. (The extension's ID itself is fixed
and the same for everyone, so you won't need to look that part up.)
`SPEC.md` calls for a real installer to automate this eventually; it
doesn't exist yet.

---

## Step 7: Set up your editor (VS Code + Claude Code)

1. Install [VS Code](https://code.visualstudio.com/) if you don't have it.
2. Open VS Code, go to Extensions (`Cmd+Shift+X`), search for **"Claude Code"**, and install the official extension.
3. In VS Code: `File > Open Folder` → select `~/Desktop/tidepool`.
4. Open the Claude Code panel inside VS Code. This gives you the same chat experience, but Claude can now see and edit the project files directly.

Tip: if the side panel feels cramped, you can pop it into its own window —
right-click the Claude Code tab and look for "Move into New Window," or use
`Cmd+Shift+P` and search "Move Editor into New Window."

---

## Step 8: Confirm you're ready to build

At this point you should have:

- [ ] The repo cloned to `~/Desktop/tidepool`
- [ ] Rust, Node, Python 3, and Xcode tools installed
- [ ] `npm install` completed in `app/`
- [ ] Engine tests passing (`engine/`, inside its `.venv`)
- [ ] `cargo build` succeeding in `app/src-tauri`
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
