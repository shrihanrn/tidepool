# Native messaging bridge — local dev setup

This is a manual step for now. In the real product, per `SPEC.md`, the
application installs the browser component and registers it itself during
onboarding — the user never touches this file. Until that installer
exists, anyone testing the extension ↔ app connection locally has to
register it by hand, once, on their own machine.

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
to a separate Python engine process over a local socket, and that engine
is the only thing that touches SQLite. If the Tidepool app isn't running,
the engine isn't running, and there's nothing on the other end of that
socket. `native_host.rs` handles this gracefully (it replies to the
extension with an error instead of hanging or crashing), but it also
means **nothing will land in SQLite** if you test the extension without
the app (or at least the engine standalone, see below) also running.

To run just the engine without the full GUI app while testing:
```bash
cd engine
source .venv/bin/activate   # after the one-time setup in the README
python -m tidepool_engine.main
```

## Steps

1. **Build the native host binary:**
   ```bash
   cd app/src-tauri
   cargo build --bin tidepool-native-host
   ```
   Note the absolute path to the resulting binary, e.g.
   `/Users/you/Desktop/tidepool/app/src-tauri/target/debug/tidepool-native-host`.

2. **Load the extension:**
   - Open `chrome://extensions`
   - Enable "Developer mode" (top right)
   - "Load unpacked" → select the `extension/` folder
   - It should show up with the ID `ghdpohjnhfdbpodiniohfnnfjmlemldg` — if
     you see a different ID, `extension/manifest.json` is missing the
     `key` field (check it wasn't stripped or edited).

3. **Fill in the manifest template:**
   Copy `app/src-tauri/native-messaging/com.tidepool.bridge.json`
   somewhere permanent (or edit in place) and replace only
   `<ABSOLUTE_PATH_TO_BINARY>` with the path from step 1. The
   `allowed_origins` ID is already correct and the same for everyone.

4. **Register it with Chrome:**

   **macOS:**
   ```bash
   mkdir -p ~/Library/Application\ Support/Google/Chrome/NativeMessagingHosts
   cp com.tidepool.bridge.json ~/Library/Application\ Support/Google/Chrome/NativeMessagingHosts/
   ```

   **Windows:** Chrome looks this up via the registry rather than a fixed
   folder. Add a key at
   `HKEY_CURRENT_USER\Software\Google\Chrome\NativeMessagingHosts\com.tidepool.bridge`
   with its default value set to the full path of your filled-in
   `com.tidepool.bridge.json`.

5. **Reload the extension** (the reload icon on its card in
   `chrome://extensions`) so it picks up the `nativeMessaging` permission.

## Verifying it worked

Switch between a couple of tabs in Chrome (each focused for at least
~1 second — shorter than that gets filtered as noise), then check the
local database. This works the same on macOS and Windows, since it reuses
the engine's own `data_dir()` rather than a platform-specific shell
command:

```bash
cd engine
source .venv/bin/activate   # .venv\Scripts\activate on Windows
python scripts/check_db.py
```

If it prints real tab titles/domains, the full pipeline — extension →
native host → engine → SQLite — is working end to end. If it says there's
no data directory or no database file yet, the engine hasn't started
successfully; if it says the database exists but has no targets, the
engine is up but nothing's reached it yet.

If nothing shows up, check `chrome://extensions` → the extension's
"service worker" devtools console for `tidepool:` log lines, which will
say whether the connection to the native host failed and why (a common
cause is a typo in the binary path or extension ID in the manifest file).
Also confirm the engine is actually running (see above) — a message
whose response is `{"type": "error", "message": "tidepool engine not
running"}` means the relay is fine and the engine just isn't up.
