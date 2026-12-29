//! Adaptador de laboratório para o caminho nativo ReplayBuffer → FFmpeg → PCM.
//! Os dois pipes são locais. O executável só é necessário ao rodar os testes.
use crate::replay::MemoryBudget;
use crate::source::{SourceError, PCM_FRAME_BYTES};
use osaka_voice::pcm::PcmSource;
use std::sync::Arc;

pub use crate::replay::ReplayBuffer;
pub use crate::source::SourceHandle;

impl PcmSource for SourceHandle {
    fn read_frame(&self) -> Result<Vec<u8>, String> {
        let frame = SourceHandle::read_frame(self).map_err(|e| e.to_string())?;
        let state = self.snapshot();
        if state.cancelled {
            return Err(SourceError::Cancelled.to_string());
        }
        // O leitor nativo completa a cauda com zeros e recolhe o processo
        // antes de devolver esse último bloco. Silêncio integral continua
        // válido. Em s16le bruto, até um resto menor que um par L/R conta.
        if state.reaped {
            if let Some(error) = state.error {
                return Err(error);
            }
            if !frame.is_empty() || !state.input_bytes.is_multiple_of(PCM_FRAME_BYTES as u64) {
                return Err("quadro PCM incompleto".into());
            }
        }
        Ok(frame)
    }

    fn cancel(&self) {
        SourceHandle::cancel(self);
    }

    fn reaped(&self) -> bool {
        self.snapshot().reaped
    }
}

pub fn buffer() -> Arc<ReplayBuffer> {
    // A fala de 36 s usa 6.912.000 bytes. Após 256 KiB, o próprio replay
    // transfere os dados para o arquivo temporário e libera a verba de RAM.
    let memory = 256 * 1024;
    let budget = Arc::new(MemoryBudget::new(memory));
    Arc::new(ReplayBuffer::new(std::env::temp_dir(), budget, memory, 8 * 1024 * 1024).unwrap())
}

pub fn spawn(replay: Arc<ReplayBuffer>) -> Arc<SourceHandle> {
    let input = [
        "-loglevel",
        "error",
        "-f",
        "s16le",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
        "-threads",
        "1",
    ]
    .map(String::from);
    let output = ["-threads", "1", "-flush_packets", "1"].map(String::from);
    Arc::new(
        SourceHandle::spawn(replay, "ffmpeg", &input, &output)
            .expect("o laboratório PCM exige ffmpeg local no PATH"),
    )
}

/// Quadro i de 20 ms a 48 kHz. Para os pares j de 0 a 959, em s16le,
/// L = 1 + (i + j) mod 30000 e R = −(1 + (3i + 7j + 17) mod 30000).
pub fn sample(index: usize) -> [u8; PCM_FRAME_BYTES] {
    let mut frame = [0; PCM_FRAME_BYTES];
    let i = index % 30_000;
    for (j, pair) in frame.as_chunks_mut::<4>().0.iter_mut().enumerate() {
        let left = 1 + ((i + j) % 30_000) as i16;
        let right = -(1 + ((3 * i + 7 * j + 17) % 30_000) as i16);
        pair[..2].copy_from_slice(&left.to_le_bytes());
        pair[2..].copy_from_slice(&right.to_le_bytes());
    }
    frame
}

pub fn source(frames: usize) -> Arc<SourceHandle> {
    let replay = buffer();
    for index in 0..frames {
        replay.append(&sample(index)).unwrap();
    }
    replay.finish(None);
    spawn(replay)
}

#[test]
fn complete_silence_is_valid_but_a_padded_tail_is_not_a_frame() {
    let replay = buffer();
    replay.append(&[0; PCM_FRAME_BYTES]).unwrap();
    replay.append(&sample(1)[..12]).unwrap();
    replay.finish(None);
    let reader = spawn(replay);
    let frame = PcmSource::read_frame(reader.as_ref()).unwrap();
    assert_eq!(frame, [0; PCM_FRAME_BYTES]);
    assert!(PcmSource::read_frame(reader.as_ref()).is_err());
    let state = reader.snapshot();
    assert!(state.reaped && !state.cancelled);
    assert_eq!(state.frames, 2); // O contador nativo inclui a cauda preenchida.
    assert_eq!(state.input_bytes, PCM_FRAME_BYTES as u64 + 12);
}

#[test]
fn normal_eof_reaps_the_decoder_and_dropping_the_reader_releases_its_budget() {
    let budget = Arc::new(MemoryBudget::new(PCM_FRAME_BYTES));
    let replay = Arc::new(
        ReplayBuffer::new(
            std::env::temp_dir(),
            budget.clone(),
            PCM_FRAME_BYTES,
            PCM_FRAME_BYTES,
        )
        .unwrap(),
    );
    replay.append(&sample(0)).unwrap();
    replay.finish(None);
    let reader = spawn(replay);
    assert_eq!(PcmSource::read_frame(reader.as_ref()).unwrap(), sample(0));
    assert!(PcmSource::read_frame(reader.as_ref()).unwrap().is_empty());
    assert!(reader.reaped());
    assert_eq!(budget.used(), PCM_FRAME_BYTES);
    drop(reader);
    assert_eq!(budget.used(), 0);
}
