//! Simulação determinística do Music Agent. Sem rede, relógio real ou saída de áudio.
#![forbid(unsafe_code)]

pub mod admission;
pub mod compatibility;
pub mod history;
pub mod jobs;
pub mod mixer;
pub mod playback;
pub mod protocol;
pub mod session;
pub mod worker;

pub use playback::worker_mixer;
