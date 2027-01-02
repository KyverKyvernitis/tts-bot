//! Local, persistent worker. Only the main thread can touch the mixer.
#![forbid(unsafe_code)]

mod pipe;
mod runtime;

use osaka_music::mixer::FRAME_MS;
use pipe::{Event, Pipe};
use runtime::Runtime;
use std::io;
use std::time::Duration;

const FRAME: Duration = Duration::from_millis(FRAME_MS);

fn run(runtime: &mut Runtime, pipe: &mut Pipe) -> io::Result<()> {
    let manual = runtime.manual();
    let start = runtime.epoch();
    let mut due = FRAME;
    loop {
        // One request at most between clock checks. In manual mode only
        // the scenario driver in Runtime::serve advances the logical clock.
        let wait = if manual {
            FRAME
        } else {
            due.saturating_sub(start.elapsed())
        };
        let event = pipe.poll(wait)?;
        if matches!(event, Event::Eof) {
            return Ok(());
        }
        let elapsed = start.elapsed();
        if !manual && elapsed >= due {
            runtime.tick(elapsed.as_millis() as u64)?;
            // Keep the original epoch even after a delayed callback.
            due += FRAME;
        }
        if let Event::Request(packet) = event {
            let result =
                packet.and_then(|bytes| runtime.serve(&bytes, start.elapsed().as_millis() as u64));
            pipe.answer(result);
        }
    }
}

fn main() -> io::Result<()> {
    let mut runtime = Runtime::new()?;
    let mut pipe = Pipe::stdio()?;
    let result = run(&mut runtime, &mut pipe);
    let finished = runtime.finish();
    let drained = pipe.finish();
    result.and(finished).and(drained)
}
