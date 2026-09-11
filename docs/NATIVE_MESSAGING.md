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
manifest has to point at your absolute binary path and your extension's
ID — both of which are specific to your machine — so it can't be checked
into git as a finished file, only as the template at
`app/src-tauri/native-messaging/com.tidepool.bridge.json`.

## Steps

1. **Build the native host binary:**
   ```bash
   cd app/src-tauri
   cargo build --bin tidepool-native-host
   ```
   Note the absolute path to the resulting binary, e.g.
   `/Users/you/Desktop/tidepool/app/src-tauri/target/debug/tidepool-native-host`.

2. **Load the extension and get its ID:**
   - Open `chrome://extensions`
   - Enable "Developer mode" (top right)
   - "Load unpacked" → select the `extension/` folder
   - Copy the ID Chrome assigns it (a long lowercase string under the
     extension's name)

3. **Fill in the manifest template:**
   Copy `app/src-tauri/native-messaging/com.tidepool.bridge.json`
   somewhere permanent (or edit in place) and replace:
   - `<ABSOLUTE_PATH_TO_BINARY>` with the path from step 1
   - `<EXTENSION_ID>` in `allowed_origins` with the ID from step 2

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

Switch between a couple of tabs in Chrome, then check the local database
directly:

```bash
# macOS
sqlite3 ~/"Library/Application Support/Tidepool"/*.sqlite3 \
  "SELECT kind, domain, title FROM targets ORDER BY last_seen DESC LIMIT 5;"
```

If rows show up with real tab titles/domains, the full pipeline —
extension → native host → SQLite — is working end to end.

If nothing shows up, check `chrome://extensions` → the extension's
"service worker" devtools console for `tidepool:` log lines, which will
say whether the connection to the native host failed and why (a common
cause is a typo in the binary path or extension ID in the manifest file).
