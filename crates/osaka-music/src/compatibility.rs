//! Offline admission checks for the controller, Phone Worker and Music Agent.
//! No refusal changes a session, reserves a job or selects another transport.

use crate::protocol::Action;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transport {
    Direct,
    Queue,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    UnadvertisedTask,
    DirectOnly,
    MissingJobHandler,
    Offline,
    UnsupportedExtension,
}

// Snapshot at 0776bbb3, before worker profile filters. The queue requires
// agreement between CORE_WORKER_JOB_TYPES (workers_registry.py:40),
// SUPPORTED_CORE_WORKER_JOB_TYPES and _execute_core_worker_job
// (phone_worker.py:302,8222). All 21 also support POST /task.
const SHARED: &[&str] = &[
    "audio_convert",
    "boot_repair",
    "boot_status",
    "diagnostic_basic",
    "ffmpeg_check",
    "ffprobe_check",
    "log_summary",
    "media_probe",
    "network_probe",
    "ping",
    "service_restart",
    "service_start",
    "service_status",
    "service_stop",
    "ssh_connection_diagnostic",
    "status",
    "tailscale_status",
    "text_stats",
    "worker_logs",
    "worker_self_check",
    "worker_update",
];

// Both queue lists advertise these, but only POST /task handles them.
const MISSING_JOB_HANDLER: &[&str] = &[
    "tts_agent_status",
    "tts_agent_synthesize",
    "tts_synthesize_benchmark",
    "tts_cache_lookup",
    "tts_cache_store",
];

// Other advertised POST /task operations (phone_worker.py:247,5036).
// E.g. music_agent_command has a job handler but is absent from the VPS list.
const DIRECT_ONLY: &[&str] = &[
    "ffmpeg_convert",
    "ffprobe_media",
    "health",
    "log_extract",
    "music_agent_command",
    "music_agent_status",
    "music_ytdlp_resolve",
    "sha256",
    "voice_agent_begin_transfer",
    "voice_agent_cancel_tts_existing",
    "voice_agent_clear_connection",
    "voice_agent_clear_handoff",
    "voice_agent_clear_session",
    "voice_agent_connection_status",
    "voice_agent_guild_status",
    "voice_agent_handoff_status",
    "voice_agent_play_tts",
    "voice_agent_play_tts_existing",
    "voice_agent_prepare_transfer",
    "voice_agent_probe_connection",
    "voice_agent_register_handoff",
    "voice_agent_register_session",
    "voice_agent_release_transfer",
    "voice_agent_status",
    "voice_agent_transfer_status",
    "zip",
];

/// Check the transport before reserving an attempt. An undocumented handler
/// alone does not establish support. Normalize as in the phone dispatchers.
pub fn check_task(transport: Transport, task: &str) -> Result<(), Refusal> {
    let name = task.trim().to_ascii_lowercase().replace('-', "_");
    let task = name.as_str();
    if SHARED.contains(&task) {
        return Ok(());
    }
    let reason = if MISSING_JOB_HANDLER.contains(&task) {
        Refusal::MissingJobHandler
    } else if DIRECT_ONLY.contains(&task) {
        Refusal::DirectOnly
    } else {
        return Err(Refusal::UnadvertisedTask);
    };
    match transport {
        Transport::Direct => Ok(()),
        Transport::Queue => Err(reason),
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Peer {
    Current,
    Candidate { receipt_lookup: bool },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wire {
    Current,
    V1,
}

/// Simulated evidence for one route, without ownership of the live session.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VoicePath {
    pub controller: Peer,
    pub bridge: Peer,
    pub agent: Peer,
    pub online: bool,
    pub audio_verified: bool,
}

impl VoicePath {
    /// A per-command receipt query cannot be emulated by legacy guild status.
    /// Play and cancel retain their legacy representation on a mixed path.
    pub fn check_command(&self, transport: Transport, action: &Action) -> Result<Wire, Refusal> {
        check_task(transport, "music_agent_command")?;
        if !self.online {
            return Err(Refusal::Offline);
        }
        let verified = Peer::Candidate {
            receipt_lookup: true,
        };
        if self.audio_verified && [self.controller, self.bridge, self.agent] == [verified; 3] {
            return Ok(Wire::V1);
        }
        match action {
            Action::Play { .. } | Action::Cancel => Ok(Wire::Current),
            Action::Query { .. } => Err(Refusal::UnsupportedExtension),
        }
    }
}
