//! Lado do executor. O estado abaixo pertence exclusivamente à VoiceSession.
//! O mixer recebe o carimbo que corresponde à reserva que ele vai consumir.
use super::{matches_play, ControlError};
use osaka_music::{
    admission::{Admission, QueueState},
    protocol::{Action, Command},
};
use osaka_voice::{session::VoiceSession, ClearReceipt, Playback};

pub fn snapshot(voice: &VoiceSession) -> Result<QueueState, ControlError> {
    let (applied, generation) = voice.control_snapshot()?;
    Ok(QueueState {
        revision: applied.revision,
        last_disabled: applied.last_disabled,
        enabled: applied.enabled,
        generation,
    })
}

pub fn authorization(
    voice: &VoiceSession,
    target: &Playback,
    play: &Command,
) -> Result<(Admission, QueueState), ControlError> {
    let Action::Play { group, part, .. } = &play.action else {
        return Err(ControlError::Conflict);
    };
    if !matches_play(target, play) || play.validate().is_err() {
        return Err(ControlError::Conflict);
    }
    let stamp = voice.reservation_stamp(target, group, *part)?;
    let admission = Admission {
        token: Some(target.play.token),
        revision: stamp.admission_revision,
        generation: stamp.queue_generation,
    };
    let state = snapshot(voice)?;
    if !state.permits(admission) {
        return Err(ControlError::Stale);
    }
    Ok((admission, state))
}

pub fn accept_cancel(
    voice: &mut VoiceSession,
    target: &Playback,
    id: &str,
) -> Result<ClearReceipt, ControlError> {
    Ok(voice.accept_cut(target, id)?)
}

pub fn prove_cancel(
    voice: &mut VoiceSession,
    target: &Playback,
    id: &str,
) -> Result<ClearReceipt, ControlError> {
    Ok(voice.prove_cut(target, id)?)
}
