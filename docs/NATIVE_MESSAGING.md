# Native messaging bridge — local dev setup

This is a manual step for now. In the real product, per `SPEC.md`, the
application installs the browser component and registers it itself during
onboarding — the user never touches this file. Until that installer
exists, anyone testing the extension ↔ app connection locally has to
register it by hand, once, on their own machine.

**Follow these steps in this exact order.** They're ordered specifically
to catch the most common failures early and in isolation, rather than
only discovering them after everything is wired together and Chrome is
reporting a generic, uninformative error. Skipping ahead (e.g. registering
with Chrome before confirming the binary works standalone) is how a
simple problem turns into a long debugging session.

## Step 0: Confirm you're actually using Google Chrome, not Edge

This sounds obvious but has caused real, hours-long confusion before:
**Microsoft Edge is also Chromium-based**, also has a `chrome://extensions`
alias, and also supports `chrome.runtime.connectNative` — but it checks a
**completely different registry location / folder** for native messaging
hosts than Chrome does. If you register everything correctly for Chrome
but the browser you're actually testing in is Edge, every check will look
fine on the Chrome side while Edge reports the host as simply not found,
with no indication anywhere that you're in the wrong browser.

Go to `chrome://version` right now and confirm the first line literally
says **"Google Chrome"** — not "Microsoft Edge." If you're not sure which
browser you normally use, check this before doing anything else below.
(Everything below assumes Google Chrome specifically. If you actually
want to test in Edge, the same steps apply but every Chrome-specific path
below needs to be the Edge equivalent instead — ask Claude to adjust if
so.)

## Why this step exists at all

Chrome will only let an extension talk to a native binary if a host
manifest is registered in an OS-specific location, naming exactly which
extension IDs are allowed to connect to it (`allowed_origins`). That
manifest has to point at your absolute binary path, which is specific to
your machine, so the finished file can't be checked into git — only the
template at `app/src-tauri/native-messaging/com.tidepool.bridge.json`.

The extension ID itself, unusually, is **not** per-machine here.
`extension/manifest.json` includes a fixed `key` field, which pins the
extension to one deterministic ID (`ghdpohjnhfdbpodiniohfnnfjmlemldg`)
regardless of which machine or filesystem path it's loaded from. Without
that `key` field, Chrome derives the ID from the absolute path the
extension was loaded from — which is why, before this was added, every
person testing this got a different ID and had to look their own up. The
template above already has the real, permanent ID filled in; only the
binary path is still a placeholder.

## The engine has to be running too

Since [`MIGRATION-python-engine.md`](MIGRATION-python-engine.md),
`native_host.rs` doesn't write to the database itself anymore — it relays
to a separate Python engine process over a local TCP socket
(`127.0.0.1:47823`), and that engine is the only thing that touches
SQLite. If the Tidepool app isn't running, the engine isn't running, and
there's nothing on the other end of that connection. `native_host.rs`
handles this gracefully (it replies to the extension with an error
instead of hanging or crashing), but it also means **nothing will land in
SQLite** if you test the extension without the app (or at least the
engine standalone, see below) also running.

To run just the engine without the full GUI app while testing:
```bash
cd engine
source .venv/bin/activate   # .venv\Scripts\activate on Windows
python -m tidepool_engine.main
```
Leave this running in its own terminal window. It should print a line
ending in `listening on 127.0.0.1:47823` — that's your confirmation it's
actually up.

## Step 1: Build the native host binary

```bash
cd app/src-tauri
cargo build --bin tidepool-native-host
```
Note the absolute path to the resulting binary:
- macOS: `.../app/src-tauri/target/debug/tidepool-native-host`
- Windows: `...\app\src-tauri\target\debug\tidepool-native-host.exe`
  (note the `.exe` — it won't exist without it)

## Step 2: Test the binary directly, before touching Chrome at all

This is the single most valuable step in this whole document. With the
engine running (see above), from the **repo root** (not `app/src-tauri`
— `cd` back out if step 1 left you there), run:
```bash
python scripts/test_native_host.py app/src-tauri/target/debug/tidepool-native-host        # macOS
python scripts\test_native_host.py app\src-tauri\target\debug\tidepool-native-host.exe     # Windows
```
(`scripts/test_native_host.py` lives at the repo root; this is a
different `scripts/` folder from the one inside `engine/` used in step 7
below — don't confuse the two.)

This sends the binary exactly what Chrome would eventually send, with no
browser involved. It should print a real `ack` with a `target_id`. If it
doesn't:
- **`{"type": "error", "message": "tidepool engine not running"}`** — the
  binary is fine, the engine isn't running or isn't reachable. Go back
  and confirm the engine step above actually printed its "listening"
  line.
- **Fails to launch the binary at all** (an `OSError` before any
  response) — the path you gave the script is wrong. Fix that before
  going further; the same path is about to go into the Chrome manifest
  in step 4, and it'll be wrong there too.

**Do not proceed past this step until it prints a real `ack`.** Every
later step (Chrome registration, the extension) can only ever be as
correct as this one — if this doesn't work, nothing downstream will
either, and Chrome will just report a generic, unhelpful error instead of
the specific one this script gives you.

## Step 3: Load the extension

- Open `chrome://extensions`
- Enable "Developer mode" (top right)
- "Load unpacked" → select the `extension/` folder
- It should show up with the ID `ghdpohjnhfdbpodiniohfnnfjmlemldg` — if
  you see a different ID, `extension/manifest.json` is missing the `key`
  field (check it wasn't stripped or edited).

## Step 4: Fill in the manifest template

Copy `app/src-tauri/native-messaging/com.tidepool.bridge.json` somewhere
permanent (or edit in place) and replace only `<ABSOLUTE_PATH_TO_BINARY>`
with the path from step 1. The `allowed_origins` ID is already correct
and the same for everyone.

**Windows-specific trap, very common**: a raw Windows path like
`C:\Users\you\...\tidepool-native-host.exe` pasted directly into the JSON
is **invalid JSON** — a single backslash starts a JSON escape sequence,
and `\U`, `\D` etc. aren't legal ones. Chrome will silently fail to parse
the manifest and report the host as simply not found, no clear error
anywhere. Use forward slashes instead (Windows accepts them fine here):
`C:/Users/you/.../tidepool-native-host.exe` — or double every backslash
if you'd rather keep native style:
`C:\\Users\\you\\...\\tidepool-native-host.exe`.

Validate the file parses before going any further:
```bash
python -c "import json; print(json.load(open('com.tidepool.bridge.json')))"
```
If that throws a `JSONDecodeError`, fix the path formatting above before
doing anything else.

## Step 5: Register it with Chrome

**macOS:**
```bash
mkdir -p ~/Library/Application\ Support/Google/Chrome/NativeMessagingHosts
cp com.tidepool.bridge.json ~/Library/Application\ Support/Google/Chrome/NativeMessagingHosts/
```

**Windows:** use `reg add` with the `/ve` flag specifically — this sets
the registry key's true **unnamed default value**, which is what Chrome
requires. Manually creating a property through some registry GUI tools
(or certain PowerShell cmdlets used incorrectly) can instead create an
actual property literally *named* `"(Default)"` as text, which looks
right at a glance but Chrome won't find — it needs the structural default
value, not a property with that name. `reg add /ve` avoids this entirely:

```powershell
reg add "HKCU\Software\Google\Chrome\NativeMessagingHosts\com.tidepool.bridge" /ve /t REG_SZ /d "C:/full/path/to/com.tidepool.bridge.json" /f
```

Verify it immediately after — the output must show `(Default)` (exactly
that, as the value *name* Windows itself reports, not something you
typed) with your manifest path next to it:
```powershell
reg query "HKCU\Software\Google\Chrome\NativeMessagingHosts\com.tidepool.bridge"
```

## Step 6: Reload the extension

Click the reload icon on the extension's card in `chrome://extensions` so
it picks up the `nativeMessaging` permission and any changes.

If you made the registry change (Windows) while Chrome was already
running, also fully quit Chrome — not just close the window: check the
system tray for a Chrome icon and Exit it, and check Task Manager for any
lingering `chrome.exe` processes and end them — then relaunch. Chrome can
cache its native messaging host list at startup.

## Step 7: Verify it worked

Switch between a couple of tabs in Chrome (each focused for at least
~1 second — shorter than that gets filtered as noise), then check the
local database:

```bash
cd engine
source .venv/bin/activate   # .venv\Scripts\activate on Windows
python scripts/check_db.py
```

If it prints real tab titles/domains, the full pipeline — extension →
native host → engine → SQLite — is working end to end.

## Troubleshooting, if step 7 still shows nothing

At this point the binary is already proven working (step 2), so the
problem is specifically in Chrome's connection to it. In order of how
often each one turns out to be the cause:

1. **Re-check step 0.** It's very easy to end up testing in Edge without
   realizing it, and every symptom looks identical to a real
   registration failure when that happens.
2. **Get the literal error, not a description of it.** `chrome://extensions`
   → the Tidepool card → "service worker" → Console tab → switch tabs →
   copy every line that appears, word for word. `"Specified native
   messaging host not found"` specifically means Chrome's registry/folder
   lookup itself is failing — re-check steps 4 and 5 exactly, especially
   the backslash trap and the `/ve` default-value requirement.
3. **Check for an enterprise policy blocking this.** On a work-managed
   machine, visit `chrome://policy` and search "NativeMessaging" — a
   `NativeMessagingBlocklist` or similar policy can silently block any
   host not explicitly allowed, producing the same "not found" error.
4. Confirm the engine is actually running (see above) — a response of
   `{"type": "error", "message": "tidepool engine not running"}` means
   the relay is fine and only the engine needs starting.

If none of this resolves it: this step is genuinely optional for local
dev (it's only needed to see live browser data; it doesn't block writing
code or running the rest of the project), and it becomes moot once
there's a real installer handling registration automatically. It's fine
to set it aside and revisit later rather than lose a lot of time to it.
