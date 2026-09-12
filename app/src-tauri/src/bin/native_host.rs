//! The native messaging bridge from SPEC.md §7 (bridge 1).
//!
//! Chrome spawns this binary as a subprocess when the extension calls
//! `chrome.runtime.connectNative(...)`, and talks to it over stdin/stdout
//! using Chrome's native messaging protocol: each message is a 4-byte
//! length header (native byte order) followed by that many bytes of
//! UTF-8 JSON. This is a real Chrome API constraint, not a style choice.
//!
//! Per MIGRATION-python-engine.md: this process no longer owns any
//! storage. It used to call directly into a Rust engine crate
//! (`storage::upsert_target`, `storage::insert_event`); now the engine is
//! a separate Python process and the sole owner of the SQLite file. This
//! binary's job is now purely translation: unwrap Chrome's length-prefixed
//! framing, forward the JSON payload almost as-is to the engine over a
//! local Unix socket (bridge 2, newline-delimited JSON), and translate
//! the engine's response back into a length-prefixed reply for Chrome.
//! Bridge 1's wire contract with the extension is unchanged by any of
//! this -- only what happens internally between reading and replying.

use std::io::{self, Read, Write};
use std::path::PathBuf;

use platform::EngineClient;

fn read_message(stdin: &mut impl Read) -> io::Result<Option<Vec<u8>>> {
    let mut len_buf = [0u8; 4];
    match stdin.read_exact(&mut len_buf) {
        Ok(()) => {}
        // Chrome closes stdin when the extension disconnects the port --
        // that's a normal shutdown, not an error.
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let len = u32::from_ne_bytes(len_buf) as usize;
    let mut buf = vec![0u8; len];
    stdin.read_exact(&mut buf)?;
    Ok(Some(buf))
}

fn write_message(stdout: &mut impl Write, value: &serde_json::Value) -> io::Result<()> {
    let bytes = serde_json::to_vec(value)?;
    stdout.write_all(&(bytes.len() as u32).to_ne_bytes())?;
    stdout.write_all(&bytes)?;
    stdout.flush()
}

/// Matches tidepool_engine.db.data_dir() / "engine.sock" on the Python
/// side exactly -- both sides need to agree on this path independently
/// since they're now separate languages with no shared code between them.
fn engine_socket_path() -> PathBuf {
    dirs::data_dir()
        .expect("could not resolve platform data directory")
        .join("Tidepool")
        .join("engine.sock")
}

#[cfg(unix)]
mod platform {
    use std::io::{self, BufRead, BufReader, Write};
    use std::os::unix::net::UnixStream;
    use std::path::Path;

    pub struct EngineClient {
        reader: BufReader<UnixStream>,
        write_stream: UnixStream,
    }

    impl EngineClient {
        pub fn connect(path: &Path) -> io::Result<Self> {
            let stream = UnixStream::connect(path)?;
            let read_stream = stream.try_clone()?;
            Ok(Self { reader: BufReader::new(read_stream), write_stream: stream })
        }

        /// One request, one response -- matches how bridge 1 already
        /// behaves with the extension, so this relay doesn't need to
        /// track request/response correlation itself.
        pub fn send(&mut self, value: &serde_json::Value) -> io::Result<serde_json::Value> {
            let mut line = serde_json::to_string(value)?;
            line.push('\n');
            self.write_stream.write_all(line.as_bytes())?;
            self.write_stream.flush()?;

            let mut response_line = String::new();
            let n = self.reader.read_line(&mut response_line)?;
            if n == 0 {
                return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "engine closed the connection"));
            }
            serde_json::from_str(&response_line)
                .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e.to_string()))
        }
    }
}

#[cfg(windows)]
mod platform {
    use std::io;
    use std::path::Path;

    /// MIGRATION-python-engine.md §2.3 marks the Windows named-pipe
    /// transport as OPEN, to be resolved during implementation -- not
    /// silently skipped, just not built yet. Connecting always fails
    /// honestly rather than pretending to support it.
    pub struct EngineClient;

    impl EngineClient {
        pub fn connect(_path: &Path) -> io::Result<Self> {
            Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "bridge 2 on Windows needs a named-pipe transport -- not implemented yet \
                 (see MIGRATION-python-engine.md §2.3)",
            ))
        }

        pub fn send(&mut self, _value: &serde_json::Value) -> io::Result<serde_json::Value> {
            unreachable!("connect always fails on windows, so send is never reached")
        }
    }
}

fn main() {
    let socket_path = engine_socket_path();
    let mut engine_client: Option<EngineClient> = None;

    let stdin = io::stdin();
    let mut stdin_lock = stdin.lock();
    let stdout = io::stdout();
    let mut stdout_lock = stdout.lock();

    eprintln!("tidepool-native-host: ready, engine socket at {}", socket_path.display());

    loop {
        let raw = match read_message(&mut stdin_lock) {
            Ok(Some(bytes)) => bytes,
            Ok(None) => {
                eprintln!("tidepool-native-host: stdin closed, exiting");
                break;
            }
            Err(e) => {
                eprintln!("tidepool-native-host: read error: {e}");
                break;
            }
        };

        let parsed: Result<serde_json::Value, _> = serde_json::from_slice(&raw);
        let response = match parsed {
            Ok(value) => {
                if engine_client.is_none() {
                    engine_client = EngineClient::connect(&socket_path).ok();
                }
                match engine_client.as_mut() {
                    Some(client) => match client.send(&value) {
                        Ok(resp) => resp,
                        Err(e) => {
                            eprintln!("tidepool-native-host: engine communication failed: {e}");
                            // Force a fresh connection attempt next message
                            // rather than repeatedly using a dead one.
                            engine_client = None;
                            serde_json::json!({ "type": "error", "message": "tidepool engine not running or unreachable" })
                        }
                    },
                    // Engine availability (migration doc §2.3): if the app
                    // isn't running, the engine isn't running, and the
                    // socket doesn't exist. Respond with a not-ready state
                    // rather than erroring or blocking the browser.
                    None => serde_json::json!({ "type": "error", "message": "tidepool engine not running" }),
                }
            }
            Err(e) => serde_json::json!({ "type": "error", "message": format!("bad message: {e}") }),
        };

        if let Err(e) = write_message(&mut stdout_lock, &response) {
            eprintln!("tidepool-native-host: write error: {e}");
            break;
        }
    }
}
