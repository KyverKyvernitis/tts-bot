//! Local cache proof only. Read a bounded MP3 on stdin in an empty scratch
//! directory. Emit one JSON line followed by the project's complete PCM frames.
use nucleo_fluxo_tts::{
    replay::{MemoryBudget, ReplayBuffer},
    source::{SourceError, SourceHandle, PCM_FRAME_BYTES},
};
use serde_json::json;
use std::{
    env, fs,
    io::{self, Read, Write},
    sync::{mpsc, Arc},
    thread,
    time::{Duration, Instant},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const LIMIT: usize = 65_536;
const PREFIX: usize = 16_384;
const WAIT: Duration = Duration::from_secs(5);

fn consume(
    source: &SourceHandle,
    replay: &ReplayBuffer,
    sample: &[u8],
    cancel: bool,
) -> Result<Vec<u8>> {
    // Exercise preparation with a live, incomplete producer. A short prefix
    // cannot supply a frame, even if the decoder accepts a truncated tail.
    let prefix = if cancel { 32 } else { PREFIX };
    replay.append(&sample[..prefix])?;
    // Bound a blocked read even on an error path and join it before returning.
    thread::scope(|scope| {
        let (tx, rx) = mpsc::channel();
        let (started, ready) = mpsc::sync_channel(0);
        scope.spawn(move || {
            if started.send(()).is_err() {
                return;
            }
            loop {
                let next = source.read_frame();
                let terminal = !matches!(&next, Ok(frame) if !frame.is_empty());
                if tx.send(next).is_err() || terminal {
                    break;
                }
            }
        });
        let result = (|| -> Result<Vec<u8>> {
            ready.recv_timeout(WAIT)?;
            if cancel {
                let deadline = Instant::now() + WAIT;
                while source.snapshot().input_bytes != prefix as u64 {
                    if Instant::now() >= deadline {
                        return Err("decoder did not consume the prefix".into());
                    }
                    thread::sleep(Duration::from_millis(1));
                }
                if !matches!(
                    rx.recv_timeout(Duration::from_millis(50)),
                    Err(mpsc::RecvTimeoutError::Timeout)
                ) {
                    return Err("expected a pending preparation read".into());
                }
                source.cancel();
                if !matches!(rx.recv_timeout(WAIT)?, Err(SourceError::Cancelled))
                    || !matches!(source.read_frame(), Err(SourceError::Cancelled))
                {
                    return Err("cancellation became EOF or decoder failure".into());
                }
                return Ok(Vec::new());
            }

            // Require a complete frame before sending the rest of the MP3.
            let mut pcm = rx.recv_timeout(WAIT)??;
            if pcm.len() != PCM_FRAME_BYTES {
                return Err("missing first frame before finish".into());
            }
            for part in sample[prefix..].chunks(31) {
                replay.append(part)?;
            }
            replay.finish(None);
            loop {
                let frame = rx.recv_timeout(WAIT)??;
                if frame.is_empty() {
                    if !source.read_frame()?.is_empty() {
                        return Err("unstable PCM EOF".into());
                    }
                    return Ok(pcm);
                }
                if frame.len() != PCM_FRAME_BYTES || pcm.len() >= 128 * PCM_FRAME_BYTES {
                    return Err("unexpected PCM frame or duration".into());
                }
                pcm.extend_from_slice(&frame);
            }
        })();
        if result.is_err() {
            source.cancel();
        }
        result
    })
}

fn main() -> Result<()> {
    let mut args = env::args().skip(1);
    let ffmpeg = args.next().ok_or("expected FFmpeg executable")?;
    let cancel = match args.next().as_deref() {
        Some("decode") => false,
        Some("cancel") => true,
        _ => return Err("expected decode or cancel".into()),
    };
    let dir = env::current_dir()?;
    if args.next().is_some() || fs::read_dir(&dir)?.next().is_some() {
        return Err("expected only the executable and mode in an empty directory".into());
    }
    let mut sample = Vec::new();
    io::stdin()
        .take((LIMIT + 1) as u64)
        .read_to_end(&mut sample)?;
    if !(PREFIX + 1..=LIMIT).contains(&sample.len()) {
        return Err("invalid proof sample length".into());
    }
    let replay = Arc::new(ReplayBuffer::new(
        &dir,
        Arc::new(MemoryBudget::new(0)),
        0,
        LIMIT,
    )?);
    let before = ["-f", "mp3", "-probesize", "32", "-analyzeduration", "0"].map(String::from);
    let source = SourceHandle::spawn(
        replay.clone(),
        &ffmpeg,
        &before,
        &["-loglevel".into(), "error".into()],
    )?;
    let pcm = consume(&source, &replay, &sample, cancel)?;
    let state = source.snapshot();
    let buffer = replay.snapshot();
    let first = pcm
        .as_chunks::<PCM_FRAME_BYTES>()
        .0
        .iter()
        .position(|frame| frame.iter().any(|&b| b != 0));
    if !state.reaped
        || state.cancelled != cancel
        || state.error.is_some()
        || state.frames != (pcm.len() / PCM_FRAME_BYTES) as u64
        || state.input_bytes != if cancel { 32 } else { sample.len() as u64 }
        || first.is_none() != cancel
        || !buffer.spilled
        || buffer.ended == cancel
        || buffer.closed
        || buffer.size as u64 != state.input_bytes
        || buffer.error.is_some()
    {
        return Err("unexpected source or replay state".into());
    }
    drop(source);
    replay.close();
    if !replay.snapshot().closed || fs::read_dir(&dir)?.next().is_some() {
        return Err("replay cleanup failed".into());
    }
    let receipt = json!({
        "input_bytes": state.input_bytes, "frames": state.frames, "frame_bytes": PCM_FRAME_BYTES,
        "first_non_silent_frame": first, "reaped": state.reaped, "cancelled": state.cancelled,
        "eof": buffer.ended, "spool_cleaned": true,
    });
    let mut output = io::stdout().lock();
    writeln!(output, "{receipt}")?;
    output.write_all(&pcm)?;
    Ok(())
}
