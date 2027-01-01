//! Shared session, input signal and independent stereo oracle.
use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    history::Track,
    mixer::{PcmFrame, FRAME_BYTES},
    playback::{Decision, Playback},
    protocol::{Action, Command, Origin, Scope},
    worker_mixer::{Audio, SpeechFrame},
};

pub const SCOPE: Scope = Scope {
    bot_id: 41,
    guild_id: 42,
};
pub const ON: QueueState = QueueState {
    revision: 7,
    enabled: true,
    last_disabled: 0,
    generation: 0,
};
pub const BACK: QueueState = QueueState {
    revision: 9,
    last_disabled: 8,
    ..ON
};
pub const FRAMES: u64 = 1_800;
pub const RESERVATION: u64 = 2;

pub fn pcm(pair: impl Fn(i16) -> (i16, i16)) -> PcmFrame {
    let mut frame = [0; FRAME_BYTES];
    for (j, bytes) in frame.as_chunks_mut::<4>().0.iter_mut().enumerate() {
        let (left, right) = pair(j as i16);
        bytes[..2].copy_from_slice(&left.to_le_bytes());
        bytes[2..].copy_from_slice(&right.to_le_bytes());
    }
    frame
}

pub fn overlay<'a>(
    play: &'a Command,
    snapshot: QueueState,
    index: u64,
    pcm: &'a [u8],
) -> SpeechFrame<'a> {
    SpeechFrame {
        play,
        admission: ON.admission(Some(RESERVATION)),
        snapshot,
        index,
        pcm,
        volume: 1.0,
    }
}

pub fn music(i: i16) -> PcmFrame {
    pcm(|j| (1_000 + 2 * i, -(1_000 + 2 * j)))
}

pub fn verify(output: Audio<'_>, i: i16, talking: bool) {
    let Audio::Pcm(bytes) = output else {
        panic!("missing PCM at frame {i}");
    };
    // At unity the result is exact. The music tags the frame in L and
    // the position within it in R. Both are recoverable even under speech.
    for (j, pair) in bytes.as_chunks::<4>().0.iter().enumerate() {
        let j = j as i16;
        let (left, right) = if talking {
            (1_001 + 3 * i + j, -(1_018 + 3 * i + 9 * j))
        } else {
            (1_000 + 2 * i, -(1_000 + 2 * j))
        };
        let [l0, l1] = left.to_le_bytes();
        let [r0, r1] = right.to_le_bytes();
        assert_eq!(*pair, [l0, l1, r0, r1], "frame {i} pair {j}");
    }
}

pub fn command() -> Command {
    Command {
        scope: SCOPE,
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: "play".into(),
        tts_request_id: "speech".into(),
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "f".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

pub fn setup() -> (Playback, Command, u64) {
    let play = command();
    let mut state = Playback::default();
    assert!(state.claim(SCOPE, play.origin.clone()));
    let music = state.music_mut(SCOPE, &play.origin).unwrap();
    assert!(music.enqueue(Track::new("track", "synthetic", 1)));
    let token = music.playback_token();
    assert_eq!(state.observe_queue(SCOPE, ON), Ok(None));
    assert_eq!(
        state.submit_via(
            &play,
            Wire::Current,
            Some(ON.admission(Some(RESERVATION))),
            0
        ),
        Ok(Decision::Accepted)
    );
    state.synthesized(&play, "test", 0).unwrap();
    (state, play, token)
}
