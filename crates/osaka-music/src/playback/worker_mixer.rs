//! Single-consumer, synchronous worker lab. No transport, codec or extra queue.
use super::{Admission, Command, Origin, Outcome, Playback, QueueState, Reject, Scope};
use crate::mixer::{Mixer, Overlay, PcmFrame, FRAME_BYTES, FRAME_MS, SAMPLES_PER_CHANNEL};
use std::borrow::BorrowMut;

/// A read from the current playback. Empty PCM signals end of track.
/// A short final read is padded by the mixer.
#[derive(Clone, Copy)]
pub struct MusicFrame<'a> {
    token: u64,
    pcm: &'a [u8],
    opus: Option<(&'a [u8], u16)>,
}

impl<'a> MusicFrame<'a> {
    pub fn pcm(token: u64, pcm: &'a [u8]) -> Self {
        Self {
            token,
            pcm,
            opus: None,
        }
    }

    /// Offer the original packet only for a copy-enabled, validated source
    /// with no effects. PCM must come from this same packet and read.
    pub fn with_opus(mut self, packet: &'a [u8], copy_kbps: u16) -> Self {
        self.opus = Some((packet, copy_kbps));
        self
    }
}

/// 04B supplies whole frames and a zero-based index per play. The empty
/// slice represents an explicit, normal EOF, never a stalled reader.
#[derive(Clone, Copy)]
pub struct SpeechFrame<'a> {
    pub play: &'a Command,
    pub admission: Admission,
    pub snapshot: QueueState,
    pub index: u64,
    pub pcm: &'a [u8],
    pub volume: f64,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Audio<'a> {
    Idle,
    Pcm(&'a PcmFrame),
    Opus(&'a [u8]),
}

#[derive(Debug)]
pub struct Rendered<'a> {
    pub audio: Audio<'a>,
    /// True only for a consumed speech frame. Rejection leaves music live.
    pub speech: Result<bool, Reject>,
}

struct Cursor {
    command_id: String,
    next: u64,
}

/// Standalone comparisons borrow a journal. A persistent worker owns it.
pub type WorkerMixer<'p> = SessionMixer<&'p mut Playback>;
pub(crate) type LocalMixer = SessionMixer<Playback>;

impl LocalMixer {
    pub(crate) fn renew(&mut self, origin: &Origin, mixer: Mixer) -> Result<(), Reject> {
        if !self.playback.claim(self.scope, origin.clone()) {
            return Err(Reject::WrongOwner);
        }
        self.origin = origin.clone();
        self.mixer = mixer;
        self.cursor = None;
        self.pcm_only = None;
        Ok(())
    }
}

pub struct SessionMixer<P> {
    playback: P,
    scope: Scope,
    origin: Origin,
    epoch: u64,
    mixer: Mixer,
    cursor: Option<Cursor>,
    pcm_only: Option<u64>,
    buffer: PcmFrame,
}

impl<'p> SessionMixer<&'p mut Playback> {
    /// Borrow the existing session. Never claim ownership on a callback.
    pub fn attach(
        playback: &'p mut Playback,
        scope: Scope,
        origin: &Origin,
        mixer: Mixer,
    ) -> Result<Self, Reject> {
        Self::new(playback, scope, origin, mixer)
    }
}

impl<P: BorrowMut<Playback>> SessionMixer<P> {
    pub(crate) fn new(
        mut playback: P,
        scope: Scope,
        origin: &Origin,
        mixer: Mixer,
    ) -> Result<Self, Reject> {
        let epoch = playback
            .borrow_mut()
            .owned_session(scope, origin)?
            .mixer_epoch;
        Ok(Self {
            epoch,
            playback,
            scope,
            origin: origin.clone(),
            mixer,
            cursor: None,
            pcm_only: None,
            buffer: [0; FRAME_BYTES],
        })
    }

    pub fn playback(&mut self) -> &mut Playback {
        self.playback.borrow_mut()
    }

    pub(crate) fn state(&self) -> &Playback {
        self.playback.borrow()
    }

    pub fn mixer(&mut self) -> &mut Mixer {
        &mut self.mixer
    }

    /// One tick. None means no read, even if a reservation is pending.
    /// Run the first tick with speech in the queue's exclusive callback.
    pub fn render<'a>(
        &'a mut self,
        music: Option<MusicFrame<'a>>,
        speech: Option<SpeechFrame<'_>>,
        now_ms: u64,
    ) -> Result<Rendered<'a>, Reject> {
        let session = self
            .playback
            .borrow_mut()
            .owned_session(self.scope, &self.origin)?;
        if session.mixer_epoch != self.epoch {
            return Err(Reject::Stale);
        }
        // A temporary gap in the reader is not an end of speech. Keep
        // ducking only after a real first frame and until the stop barrier.
        let speaking = session.active.as_ref().is_some_and(|id| {
            !session.cancelled.contains(id)
                && session
                    .latest
                    .get(id)
                    .and_then(|c| session.journal.get(c))
                    .is_some_and(|e| {
                        e.progress.first_frame
                            && !e.terminal()
                            && e.command.remaining_ms(now_ms) > 0
                    })
        });
        let history = &mut session.music;
        let token = history.playback_token();
        if session.active.is_some() || history.paused() {
            self.pcm_only = Some(token);
        }
        let music = music.filter(|m| history.current().is_some() && token == m.token);
        let music = match music {
            Some(_) if history.paused() => None,
            Some(m) if m.pcm.is_empty() => {
                history.finish(token);
                None
            }
            Some(m) => {
                history.update_playback(
                    token,
                    history.position_ms().saturating_add(FRAME_MS),
                    false,
                );
                Some(m)
            }
            None => None,
        };

        let accepted = speech.map_or(Ok(false), |s| self.consume(s, now_ms));
        // The reference snapshots overlays before reading EOF. Keep the
        // ducked music on that tick, but never invent a 04B speech frame.
        let overlay = speech
            .filter(|_| accepted.is_ok())
            .map(|s| Overlay::new(s.pcm, s.volume))
            .or_else(|| speaking.then(|| Overlay::new(&[], 0.0)));
        let mixed = self.mixer.mix(music.map(|m| m.pcm), overlay.as_slice());
        let audio = match mixed {
            Some(frame) if music.is_some() || accepted == Ok(true) => {
                self.buffer = frame;
                self.output(music)
            }
            _ => Audio::Idle,
        };
        Ok(Rendered {
            audio,
            speech: accepted,
        })
    }

    fn consume(&mut self, input: SpeechFrame<'_>, now_ms: u64) -> Result<bool, Reject> {
        let SpeechFrame {
            play,
            admission,
            snapshot,
            index,
            pcm,
            ..
        } = input;
        if play.scope != self.scope || play.origin != self.origin {
            return Err(Reject::WrongOwner);
        }
        if !pcm.is_empty() && pcm.len() != FRAME_BYTES {
            return Err(Reject::Invalid);
        }
        let session = self
            .playback
            .borrow_mut()
            .sessions
            .get_mut(&self.scope)
            .ok_or(Reject::Stale)?;
        let entry = session.original(play)?;
        if index == 0 {
            // Do not let a duplicate first frame apply an old queue snapshot.
            if pcm.is_empty()
                || entry.progress.first_frame
                || !self
                    .playback
                    .borrow_mut()
                    .consume_reserved(play, admission, snapshot, now_ms)?
            {
                return Err(Reject::Stale);
            }
            self.cursor = Some(Cursor {
                command_id: play.command_id.clone(),
                next: 1,
            });
            return Ok(true);
        }

        // A lost reply may leave Unknown. Only this running consumer has
        // the original cursor. Rebinding a route cannot restart that source.
        let cursor = self.cursor.as_mut().ok_or(Reject::Stale)?;
        if cursor.command_id != play.command_id
            || cursor.next != index
            || entry.admission != admission
            || !entry.progress.first_frame
            || entry.terminal()
            || session.active.as_ref() != Some(&play.tts_request_id)
            || session.latest.get(&play.tts_request_id) != Some(&play.command_id)
            || session.cancelled.contains(&play.tts_request_id)
        {
            return Err(Reject::Stale);
        }
        if play.remaining_ms(now_ms) == 0 {
            return Err(Reject::Expired);
        }
        if pcm.is_empty() {
            let entry = session
                .journal
                .get_mut(&play.command_id)
                .ok_or(Reject::Stale)?;
            entry.record(Outcome::Completed, Some(true));
            session.active = None;
            self.cursor = None;
            return Ok(false);
        }
        cursor.next = index.checked_add(1).ok_or(Reject::Invalid)?;
        Ok(true)
    }

    fn output<'a>(&'a mut self, music: Option<MusicFrame<'a>>) -> Audio<'a> {
        if let Some(m) = music {
            if let Some((packet, kbps)) = m.opus {
                if self.pcm_only != Some(m.token)
                    && (self.mixer.music_volume() - 1.0).abs() <= 0.000001
                    && packet.len() <= usize::from(kbps) * 5 / 2
                    && packet_is_20ms(packet)
                    && m.pcm == self.buffer
                {
                    return Audio::Opus(packet);
                }
            }
            // Never switch back to copy on the same playback after DSP.
            self.pcm_only = Some(m.token);
        }
        Audio::Pcm(&self.buffer)
    }
}

// Mirror the phone's per-packet TOC check. Full framing and decoding
// already happened at the source, outside this lab.
fn packet_is_20ms(packet: &[u8]) -> bool {
    if !(1..=1275).contains(&packet.len()) {
        return false;
    }
    let toc = packet[0];
    let config = usize::from((toc >> 3) & 3);
    let samples = if toc & 0x80 != 0 {
        120 << config
    } else if toc & 0x60 == 0x60 {
        if toc & 8 != 0 {
            960
        } else {
            480
        }
    } else {
        [480, 960, 1920, 2880][config]
    };
    let count = match toc & 3 {
        0 => 1,
        3 => packet.get(1).map_or(0, |b| usize::from(b & 63)),
        _ => 2,
    };
    samples * count == SAMPLES_PER_CHANNEL
}
