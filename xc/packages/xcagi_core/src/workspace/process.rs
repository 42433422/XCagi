//! Bounded terminal sessions for commands already authorized and sandboxed by
//! the owning workspace. Like Codex unified_exec, a yield is not a timeout.
//! Only the per-session monitor owns the child, drains output and reaps it.
use indexmap::IndexMap;
use serde::Serialize;
use std::{
    collections::VecDeque,
    fs::File,
    io::{self, ErrorKind, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::process::{CommandExt, ExitStatusExt},
    },
    process::{Child, Command, ExitStatus, Stdio},
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Condvar, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const MAX_SESSIONS: usize = 8;
const MAX_BYTES: usize = 256 * 1024;
use super::MAX_STDIN;
static NEXT_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Serialize)]
pub struct Output {
    pub session_id: Option<u64>,
    pub exit_code: Option<i32>,
    pub output: String,
    pub truncated: bool,
    pub timed_out: bool,
    pub cancelled: bool,
}

#[derive(Default)]
pub struct Sessions(Mutex<Registry>);
#[derive(Default)]
struct Registry {
    sessions: IndexMap<u64, Arc<Session>>,
    closed: bool,
}

#[derive(Default)]
struct State {
    output: VecDeque<u8>,
    truncated: bool,
    input: VecDeque<u8>,
    stop: bool,
    consumed: bool,
    done: Option<io::Result<(ExitStatus, bool)>>,
}

#[derive(Default)]
struct Shared {
    state: Mutex<State>,
    notify: Condvar,
}

struct Session {
    tty: bool,
    shared: Arc<Shared>,
    interaction: Mutex<()>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

impl Sessions {
    pub fn exec_command(
        &self,
        command: Command,
        tty: bool,
        yield_time_ms: u64,
        timeout_ms: u64,
    ) -> io::Result<Output> {
        let (id, session) = {
            let mut registry = self.0.lock().unwrap();
            if registry.closed {
                return Err(ErrorKind::BrokenPipe.into());
            }
            let sessions = &mut registry.sessions;
            if sessions.len() >= MAX_SESSIONS {
                // Only discard unclaimed exits. Never evict a running session.
                let old = sessions
                    .iter()
                    .find(|(_, s)| {
                        Arc::strong_count(s) == 1 && s.shared.state.lock().unwrap().done.is_some()
                    })
                    .map(|(&k, _)| k);
                let Some(old) = old else {
                    return Err(io::Error::new(
                        ErrorKind::WouldBlock,
                        "session limit reached",
                    ));
                };
                sessions.shift_remove(&old);
            }
            let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
            let session = Arc::new(Session::spawn(command, tty, timeout_ms)?);
            sessions.insert(id, session.clone());
            (id, session)
        };
        self.interact(id, session, "", yield_time_ms)
    }

    pub fn write_stdin(
        &self,
        session_id: u64,
        chars: &str,
        yield_time_ms: u64,
    ) -> io::Result<Output> {
        let session = self
            .0
            .lock()
            .unwrap()
            .sessions
            .get(&session_id)
            .cloned()
            .ok_or(ErrorKind::NotFound)?;
        self.interact(session_id, session, chars, yield_time_ms)
    }

    fn interact(&self, id: u64, session: Arc<Session>, chars: &str, ms: u64) -> io::Result<Output> {
        let _guard = session
            .interaction
            .try_lock()
            .map_err(|_| ErrorKind::WouldBlock)?;
        let shared = &session.shared;
        let mut state = shared.state.lock().unwrap();
        if state.consumed {
            return Err(ErrorKind::NotFound.into());
        }
        if !chars.is_empty() {
            if !session.tty || chars.len() > MAX_STDIN {
                return Err(ErrorKind::InvalidInput.into());
            }
            if state.stop || state.done.is_some() {
                return Err(ErrorKind::BrokenPipe.into());
            }
            if state.input.len() + chars.len() > MAX_STDIN {
                return Err(ErrorKind::WouldBlock.into());
            }
            state.input.extend(chars.as_bytes());
            shared.notify.notify_all();
        }
        let wait = Duration::from_millis(ms.min(30_000));
        let (mut state, _) = shared
            .notify
            .wait_timeout_while(state, wait, |s| s.done.is_none())
            .unwrap();
        let finished = state.done.take();
        state.consumed = finished.is_some();
        let cancelled = state.stop;
        let mut truncated = std::mem::take(&mut state.truncated);
        let bytes = state.output.make_contiguous();
        // Preserve an incomplete final codepoint for the next poll.
        let end = if finished.is_none() {
            std::str::from_utf8(bytes)
                .err()
                .filter(|e| e.error_len().is_none())
                .map_or(bytes.len(), |e| e.valid_up_to())
        } else {
            bytes.len()
        };
        let mut output = String::from_utf8_lossy(&bytes[..end]).into_owned();
        if output.len() > MAX_BYTES {
            truncated = true;
            output.truncate(output.floor_char_boundary(MAX_BYTES));
        }
        state.output.drain(..end);
        drop(state);
        let mut response = Output {
            session_id: Some(id),
            exit_code: None,
            output,
            truncated,
            timed_out: false,
            cancelled,
        };
        if let Some(result) = finished {
            self.0.lock().unwrap().sessions.shift_remove(&id);
            let (status, timeout) = result?;
            response.session_id = None;
            response.exit_code = status.code().or_else(|| status.signal().map(|n| 128 + n));
            response.timed_out = timeout;
        }
        Ok(response)
    }

    pub fn cancel(&self, id: u64) -> bool {
        // Count a terminating job against the limit until it has been reaped.
        let mut registry = self.0.lock().unwrap();
        if let Some(session) = registry.sessions.shift_remove(&id) {
            session.stop();
            true
        } else {
            false
        }
    }
    pub fn cancel_all(&self) {
        let sessions = {
            let mut registry = self.0.lock().unwrap();
            registry.closed = true;
            std::mem::take(&mut registry.sessions)
        };
        for session in sessions.values() {
            session.stop();
        }
    }
}

impl Drop for Sessions {
    fn drop(&mut self) {
        self.cancel_all();
    }
}

pub(crate) fn private_session(command: &mut Command, tty: bool) {
    // SAFETY: only session and terminal syscalls in the post-fork child.
    unsafe {
        command.pre_exec(move || {
            if libc::setsid() == -1 || (tty && libc::ioctl(0, libc::TIOCSCTTY as _, 0) == -1) {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
}

impl Session {
    fn spawn(mut command: Command, tty: bool, timeout_ms: u64) -> io::Result<Self> {
        let parent = stdio(&mut command, tty)?;
        private_session(&mut command, tty);
        let deadline = Instant::now() + Duration::from_millis(timeout_ms.clamp(1, 600_000));
        let mut group = Group {
            child: command.spawn()?,
            reaped: false,
            terminal: parent,
            tty,
        };
        drop(command);
        let shared = Arc::new(Shared::default());
        let watcher = shared.clone();
        let worker = thread::Builder::new()
            .name("xcagi-session".into())
            .spawn(move || {
                let result = group.monitor(&watcher, deadline);
                drop(group);
                watcher.state.lock().unwrap().done = Some(result);
                watcher.notify.notify_all();
            })?;
        Ok(Self {
            tty,
            shared,
            interaction: Mutex::new(()),
            worker: Mutex::new(Some(worker)),
        })
    }
    fn stop(&self) {
        {
            let mut state = self.shared.state.lock().unwrap();
            if state.done.is_none() {
                state.stop = true;
            }
        }
        self.shared.notify.notify_all();
        if let Some(worker) = self.worker.lock().unwrap().take() {
            let _ = worker.join();
        }
    }
}

fn stdio(command: &mut Command, tty: bool) -> io::Result<File> {
    let parent = if tty {
        let (mut master, mut slave) = (-1, -1);
        let mut size = libc::winsize {
            ws_row: 24,
            ws_col: 80,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        // SAFETY: openpty writes two distinct owned descriptors on success.
        let (master, slave) = unsafe {
            if libc::openpty(
                &mut master,
                &mut slave,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut size,
            ) != 0
            {
                return Err(io::Error::last_os_error());
            }
            (File::from_raw_fd(master), File::from_raw_fd(slave))
        };
        for fd in [&master, &slave] {
            if unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
                return Err(io::Error::last_os_error());
            }
        }
        command
            .stdin(slave.try_clone()?)
            .stdout(slave.try_clone()?)
            .stderr(slave);
        master
    } else {
        let (reader, writer) = io::pipe()?;
        command
            .stdin(Stdio::null())
            .stdout(writer.try_clone()?)
            .stderr(writer);
        File::from(OwnedFd::from(reader))
    };
    // Neither a blocked reader nor a full terminal may prevent timeout cleanup.
    let fd = parent.as_raw_fd();
    unsafe {
        let flags = libc::fcntl(fd, libc::F_GETFL);
        if flags < 0 || libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(parent)
}

// Never reap the leader before signalling its group. A delayed cleanup must
// not target a recycled process ID, even when a descendant retains stdout.
struct Group {
    child: Child,
    terminal: File,
    tty: bool,
    reaped: bool,
}

// Adapted from Codex utils/pty/src/process_group.rs. On macOS a denied
// group signal can coexist with permission to signal the owned members.
fn kill_group(pgid: libc::pid_t) -> bool {
    // SAFETY: caller supplies a positive, dedicated child group id.
    if unsafe { libc::killpg(pgid, libc::SIGKILL) } == 0 {
        return true;
    }
    #[cfg(target_os = "macos")]
    if io::Error::last_os_error().kind() == ErrorKind::PermissionDenied {
        let mut pids = vec![0 as libc::pid_t; 16];
        loop {
            // SAFETY: length is in bytes, bounded to 256 KiB.
            let n = unsafe {
                libc::proc_listpgrppids(
                    pgid,
                    pids.as_mut_ptr().cast(),
                    std::mem::size_of_val(pids.as_slice()) as _,
                )
            };
            if n <= 0 {
                break;
            }
            if n as usize >= pids.len() && pids.len() < 65_536 {
                pids.resize(pids.len() * 2, 0);
                continue;
            }
            for pid in pids.into_iter().take(n as usize) {
                // SAFETY: recheck group membership after enumeration.
                unsafe {
                    if pid > 1 && libc::getpgid(pid) == pgid {
                        libc::kill(pid, libc::SIGKILL);
                    }
                }
            }
            break;
        }
    }
    false
}

pub(crate) fn exited(child: &Child) -> io::Result<bool> {
    // SAFETY: a zeroed siginfo_t detects the no-change case for WNOHANG.
    unsafe {
        let mut info: libc::siginfo_t = std::mem::zeroed();
        if libc::waitid(
            libc::P_PID,
            child.id() as _,
            &mut info,
            libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
        ) < 0
        {
            let e = io::Error::last_os_error();
            return if e.kind() == ErrorKind::Interrupted {
                Ok(false)
            } else {
                Err(e)
            };
        }
        Ok(info.si_pid() != 0)
    }
}

#[cfg(feature = "python")]
pub(crate) fn stop_session(child: &Child) -> bool {
    let pid = child.id() as libc::pid_t;
    // macOS hides a zombie's session. WNOWAIT proves the setsid leader
    // is still our child and reserves its pid until we reap it.
    pid > 1
        && match exited(child) {
            Ok(true) => kill_group(pid),
            Ok(false) => {
                (unsafe { libc::getsid(pid) == pid && libc::getpgid(pid) == pid })
                    && kill_group(pid)
            }
            Err(_) => false,
        }
}

impl Group {
    fn finish(&mut self) -> io::Result<ExitStatus> {
        let pid = self.child.id() as libc::pid_t;
        // SAFETY: the leader is still owned and unreaped. A terminal may put
        // its foreground job into another process group in the same session.
        unsafe {
            if self.tty {
                let fg = libc::tcgetpgrp(self.terminal.as_raw_fd());
                if fg > 1 && fg != pid && libc::getsid(fg) == pid {
                    kill_group(fg);
                }
            }
            if !kill_group(pid) {
                let _ = self.child.kill();
            }
        }
        let result = self.child.wait();
        self.reaped = true;
        result
    }

    fn drain(&mut self, shared: &Shared) -> io::Result<bool> {
        let mut bytes = [0u8; 16384];
        // Limit one pass so continuous output cannot starve input or cancellation.
        for _ in 0..16 {
            let n = match self.terminal.read(&mut bytes) {
                Ok(0) => return Ok(false),
                Ok(n) => n,
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e)
                    if e.kind() == ErrorKind::WouldBlock
                        || (self.tty && e.raw_os_error() == Some(libc::EIO)) =>
                {
                    return Ok(false)
                }
                Err(e) => return Err(e),
            };
            let mut state = shared.state.lock().unwrap();
            let excess = (state.output.len() + n).saturating_sub(MAX_BYTES);
            if excess > 0 {
                state.truncated = true;
                state.output.drain(..excess);
            }
            state.output.extend(&bytes[..n]);
        }
        Ok(true)
    }

    fn monitor(&mut self, shared: &Shared, deadline: Instant) -> io::Result<(ExitStatus, bool)> {
        loop {
            let more = self.drain(shared)?;
            let exited = exited(&self.child).inspect_err(|e| {
                self.reaped = e.raw_os_error() == Some(libc::ECHILD);
            })?;
            let mut state = shared.state.lock().unwrap();
            let now = Instant::now();
            if exited || state.stop || now >= deadline {
                let timeout = !exited && !state.stop;
                drop(state);
                let status = self.finish()?;
                // Drain buffered bytes after exit, without waiting for EOF on
                // an inherited descriptor held by an unrelated process.
                for _ in 0..8 {
                    if !self.drain(shared)? {
                        break;
                    }
                }
                return Ok((status, timeout));
            }
            if !state.input.is_empty() {
                match self.terminal.write(state.input.make_contiguous()) {
                    Ok(n) => {
                        state.input.drain(..n);
                    }
                    Err(e)
                        if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::Interrupted) => {}
                    Err(e) => return Err(e),
                }
            }
            if !more {
                let wait = (deadline - now).min(Duration::from_millis(10));
                drop(shared.notify.wait_timeout(state, wait).unwrap());
            }
        }
    }
}

impl Drop for Group {
    fn drop(&mut self) {
        if !self.reaped {
            let _ = self.finish();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Fixed host fixtures only. No shell, workspace input or inherited secrets.
    fn sleeper() -> Command {
        let mut cmd = Command::new("/bin/sleep");
        cmd.env_clear().arg("20");
        cmd
    }

    #[test]
    fn poll_is_owner_scoped_and_pipe_input_is_rejected() {
        let owner = Sessions::default();
        let first = owner.exec_command(sleeper(), false, 0, 500).unwrap();
        let id = first.session_id.unwrap();
        assert_eq!(
            Sessions::default()
                .write_stdin(id, "", 0)
                .unwrap_err()
                .kind(),
            ErrorKind::NotFound
        );
        assert_eq!(
            owner.write_stdin(id, "x", 0).unwrap_err().kind(),
            ErrorKind::InvalidInput
        );
        let last = owner.write_stdin(id, "", 3000).unwrap();
        assert!(last.timed_out && !last.cancelled);
        assert_eq!(last.session_id, None);
        assert_eq!(last.exit_code, Some(128 + libc::SIGKILL));
        assert!(owner.write_stdin(id, "", 0).is_err());
    }

    #[test]
    fn output_is_bounded_without_blocking_the_writer() {
        let owner = Sessions::default();
        let mut head = Command::new("/usr/bin/head");
        head.env_clear().args(["-c", "300000", "/dev/zero"]);
        let reply = owner.exec_command(head, false, 5000, 5000).unwrap();
        assert_eq!(reply.exit_code, Some(0));
        assert!(reply.truncated);
        assert_eq!(reply.output.len(), MAX_BYTES);
    }

    #[test]
    fn terminal_supports_input_and_eof() {
        let owner = Sessions::default();
        let mut cat = Command::new("/bin/cat");
        cat.env_clear();
        let id = owner
            .exec_command(cat, true, 0, 5000)
            .unwrap()
            .session_id
            .unwrap();
        let last = owner.write_stdin(id, "fixture\n\x04", 3000).unwrap();
        assert!(last.output.contains("fixture"));
        assert_eq!(last.exit_code, Some(0));
        assert_eq!(last.session_id, None);
    }

    #[test]
    fn cancelling_one_allows_reuse_but_shutdown_is_permanent() {
        let owner = Sessions::default();
        let id = owner
            .exec_command(sleeper(), false, 0, 5000)
            .unwrap()
            .session_id
            .unwrap();
        assert!(owner.cancel(id));
        assert!(!owner.cancel(id));
        owner.exec_command(sleeper(), false, 0, 5000).unwrap();
        owner.cancel_all();
        assert_eq!(
            owner
                .exec_command(sleeper(), false, 0, 5000)
                .unwrap_err()
                .kind(),
            ErrorKind::BrokenPipe
        );
    }
}
