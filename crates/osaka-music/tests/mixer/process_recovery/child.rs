//! Test client for the real mixer process. Neither a blocked pipe nor an
//! assertion failure should leave a child running or hang a test indefinitely.
use osaka_music::worker::control::{Request, MAX_CONTROL_BYTES};
use serde_json::Value;
use std::{
    io::{self, BufRead, BufReader, Read, Write},
    process::{Child, Command, ExitStatus, Stdio},
    sync::mpsc::{self, Receiver, RecvTimeoutError, Sender},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const TIMEOUT: Duration = Duration::from_secs(5);
type WriteRequest = (Vec<u8>, Sender<io::Result<()>>);

pub struct Session {
    child: Child,
    input: Option<Sender<WriteRequest>>,
    output: Option<Receiver<Vec<u8>>>,
    threads: Vec<JoinHandle<()>>,
}

impl Session {
    pub fn spawn(cmd: &mut Command) -> Self {
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut stdin = child.stdin.take().unwrap();
        let mut stdout = BufReader::new(child.stdout.take().unwrap());
        let (input, writes) = mpsc::channel::<WriteRequest>();
        let (lines, output) = mpsc::sync_channel(1);
        let mut session = Self {
            child,
            input: Some(input),
            output: Some(output),
            threads: Vec::new(),
        };
        session.threads.push(thread::spawn(move || {
            for (chunk, ack) in writes {
                let result = stdin.write_all(&chunk).and_then(|_| stdin.flush());
                if ack.send(result).is_err() {
                    break;
                }
            }
        }));
        session.threads.push(thread::spawn(move || loop {
            let mut bytes = Vec::new();
            let mut limited = stdout.by_ref().take((MAX_CONTROL_BYTES + 1) as u64);
            if limited.read_until(b'\n', &mut bytes).unwrap() == 0 {
                break;
            }
            assert_eq!(bytes.pop(), Some(b'\n'), "unframed or oversized reply");
            if lines.send(bytes).is_err() {
                break;
            }
        }));
        session
    }

    pub fn id(&self) -> u32 {
        self.child.id()
    }

    pub fn write(&self, bytes: &[u8]) {
        self.start_write(bytes.to_vec())
            .recv_timeout(TIMEOUT)
            .expect("write timed out")
            .unwrap();
    }

    pub fn start_write(&self, bytes: Vec<u8>) -> Receiver<io::Result<()>> {
        let (ack, result) = mpsc::channel();
        self.input.as_ref().unwrap().send((bytes, ack)).unwrap();
        result
    }

    pub fn read(&self) -> Vec<u8> {
        // A single manual-mode command may render 1,800 frames in debug
        // before replying, including simultaneous builds on the same host.
        self.output
            .as_ref()
            .unwrap()
            .recv_timeout(Duration::from_secs(30))
            .expect("missing reply")
    }

    pub fn silence(&self, duration: Duration) {
        assert_eq!(
            self.output.as_ref().unwrap().recv_timeout(duration),
            Err(RecvTimeoutError::Timeout),
            "unexpected reply or closed stream"
        );
    }

    pub fn round_trip(&self, bytes: &[u8]) -> Vec<u8> {
        let mut line = bytes.to_vec();
        line.push(b'\n');
        self.write(&line);
        self.read()
    }

    pub fn exchange(&self, req: &Request, now_ms: u64) -> Value {
        req.send_at(&mut |packet: &[u8]| Ok(self.round_trip(packet)), now_ms)
            .unwrap()
    }

    pub fn close_input(&mut self) {
        self.input.take();
    }

    pub fn wait(&mut self) -> ExitStatus {
        let deadline = Instant::now() + Duration::from_secs(8);
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                return status;
            }
            assert!(Instant::now() < deadline, "child {} stuck", self.id());
            thread::park_timeout(Duration::from_millis(2));
        }
    }

    pub fn shutdown(&mut self) {
        self.close_input();
        assert!(self.wait().success());
        self.check_eof();
    }

    pub fn expect_rejection(&mut self) {
        // Keep stdin open so EOF cannot be mistaken for a startup refusal.
        assert!(!self.wait().success());
        self.close_input();
        self.check_eof();
    }

    fn check_eof(&mut self) {
        assert_eq!(
            self.output.as_ref().unwrap().recv_timeout(TIMEOUT),
            Err(RecvTimeoutError::Disconnected),
            "extra reply or inherited stdout"
        );
        for handle in self.threads.drain(..) {
            handle.join().unwrap();
        }
    }

    pub fn kill(&mut self) {
        self.child.kill().unwrap();
        assert!(!self.wait().success());
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        self.close_input();
        self.output.take();
        if self.child.try_wait().ok().flatten().is_none() {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
        for thread in self.threads.drain(..) {
            let _ = thread.join();
        }
    }
}
