//! Synchronous PCM path of the phone's `AgentMixedAudioSource`.
//!
//! Keep one mixer per session. Input and output are interleaved left/right
//! signed 16-bit little-endian samples. The caller owns the sources, reads
//! them once per tick and handles cancellation, session lifetime and Opus.
//! No optional bass or vocal processing is applied here.

pub const SAMPLE_RATE: usize = 48_000;
pub const FRAME_MS: u64 = 20;
pub const SAMPLES_PER_CHANNEL: usize = SAMPLE_RATE * FRAME_MS as usize / 1000;
pub const FRAME_BYTES: usize = SAMPLES_PER_CHANNEL * 2 * size_of::<i16>();
pub type PcmFrame = [u8; FRAME_BYTES];

const UNITY_EPSILON: f64 = 0.001;
const MUSIC_MAX: f64 = 1.5;
const MIX_CEILING: f64 = 32_000.0;
const STEP_BYTES: usize = FRAME_BYTES / 4;

/// The phone uses audioop.mul when available and Python int() otherwise.
/// Music boost above unity always truncates before soft limiting.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rounding {
    Audioop,
    Truncate,
}

impl Rounding {
    fn scale(self, sample: i16, gain: f64) -> i16 {
        let scaled = f64::from(sample) * gain;
        // A float-to-i16 cast saturates and truncates toward zero.
        match self {
            Self::Audioop => scaled.floor() as i16,
            Self::Truncate => scaled as i16,
        }
    }
}

// Python uses max(0, min(upper, value)), which picks upper for NaN.
fn bounded(value: f64, upper: f64) -> f64 {
    if value.is_nan() {
        upper
    } else {
        value.clamp(0.0, upper)
    }
}

/// A borrowed TTS frame. An empty frame marks EOF for a source that was
/// still present at the start of this tick. Remove it on the next tick.
#[derive(Debug, Clone, Copy)]
pub struct Overlay<'a> {
    frame: &'a [u8],
    volume: f64,
}

impl<'a> Overlay<'a> {
    pub fn new(frame: &'a [u8], volume: f64) -> Self {
        Self {
            frame: &frame[..frame.len().min(FRAME_BYTES)],
            volume: bounded(volume, 2.0),
        }
    }
}

/// Gain history is local to one stream and survives individual TTS overlays.
#[derive(Debug, Clone)]
pub struct Mixer {
    music_volume: f64,
    duck_factor: f64,
    music_gain: f64,
    mix_gain: f64,
    limited_frames: u64,
    rounding: Rounding,
    pending_eof: bool,
}

impl Mixer {
    pub fn new(music_volume: f64, duck_factor: f64) -> Self {
        let music_volume = bounded(music_volume, MUSIC_MAX);
        Self {
            music_volume,
            duck_factor: bounded(duck_factor, 1.0),
            music_gain: music_volume,
            mix_gain: 1.0,
            limited_frames: 0,
            rounding: Rounding::Audioop,
            pending_eof: false,
        }
    }

    pub fn with_rounding(mut self, rounding: Rounding) -> Self {
        self.rounding = rounding;
        self
    }

    /// Configured gain before ducking and smoothing. Opus passthrough also
    /// requires that the processed frame still matches the input bytes.
    pub fn music_volume(&self) -> f64 {
        self.music_volume
    }

    /// Set the target music gain (0–150%). Changes are smoothed on read.
    pub fn set_music_volume(&mut self, volume: f64) {
        self.music_volume = bounded(volume, MUSIC_MAX);
    }

    /// Fraction of the music gain to retain while any speech source is present.
    pub fn set_duck_factor(&mut self, factor: f64) {
        self.duck_factor = bounded(factor, 1.0);
    }

    /// Frames with a shared limiter gain below 0.999, including its release.
    pub fn limited_frames(&self) -> u64 {
        self.limited_frames
    }

    /// An asynchronous source can prove EOF between callbacks. Preserve the
    /// reference's final ducked tick without delivering another speech frame.
    /// Do not call for explicit cuts or for inline EOF overlays.
    pub fn defer_speech_eof(&mut self) {
        self.pending_eof = true;
    }

    /// Process one 20 ms frame without heap allocation. Short inputs have a
    /// zero-filled tail. Ignore bytes after the first frame, even for peaks.
    /// Missing or empty music with no speech sources produces no frame.
    pub fn mix(&mut self, music: Option<&[u8]>, speech: &[Overlay<'_>]) -> Option<PcmFrame> {
        let music = music.unwrap_or_default();
        let eof = std::mem::take(&mut self.pending_eof);
        if music.is_empty() && speech.is_empty() {
            return None;
        }
        let final_overlay = [Overlay::new(&[], 0.0)];
        let speech = if eof && speech.is_empty() {
            &final_overlay
        } else {
            speech
        };

        let mut output = [0; FRAME_BYTES];
        if !music.is_empty() {
            let len = music.len().min(FRAME_BYTES);
            output[..len].copy_from_slice(&music[..len]);
            let factor = if speech.is_empty() {
                1.0
            } else {
                self.duck_factor
            };
            self.smooth_music(&mut output, self.music_volume * factor);
        }

        // Unmixed music at unity must be byte-identical, even at full scale.
        if speech.is_empty() && self.mix_gain >= 0.999 {
            self.mix_gain = 1.0;
            return Some(output);
        }

        // Estimate the bound before saturating any individual voice. Apply
        // the same gain to all channels, then round each term before adding.
        let mut bound = peak(&output);
        for layer in speech {
            bound += peak(layer.frame) * layer.volume;
        }
        let safe = if bound > MIX_CEILING {
            MIX_CEILING / bound
        } else {
            1.0
        };
        self.mix_gain = safe.min(self.mix_gain + (1.0 - self.mix_gain) / 8.0);
        if self.mix_gain < 0.999 {
            self.limited_frames = self.limited_frames.saturating_add(1);
        }
        self.scale_frame(&mut output, self.mix_gain);
        for layer in speech {
            let mut gain = layer.volume * self.mix_gain;
            if (gain - 1.0).abs() <= UNITY_EPSILON {
                gain = 1.0;
            }
            let base = output.as_chunks_mut::<2>().0;
            for (dst, sample) in base.iter_mut().zip(samples(layer.frame)) {
                let voice = self.rounding.scale(sample, gain);
                *dst = i16::from_le_bytes(*dst).saturating_add(voice).to_le_bytes();
            }
        }
        Some(output)
    }

    fn smooth_music(&mut self, output: &mut PcmFrame, target: f64) {
        let previous = self.music_gain;
        if (target - previous).abs() <= UNITY_EPSILON {
            self.music_gain = target;
            self.scale_frame(output, target);
            return;
        }
        // Four stereo-aligned 5 ms steps, with faster attack than release.
        let rate = if target < previous { 0.5 } else { 1.0 / 6.0 };
        self.music_gain = previous + (target - previous) * rate;
        let (steps, _) = output.as_chunks_mut::<STEP_BYTES>();
        for (i, block) in steps.iter_mut().enumerate() {
            let gain = previous + (self.music_gain - previous) * (i + 1) as f64 / 4.0;
            self.scale_frame(block, gain);
        }
    }

    fn scale_frame(&self, frame: &mut [u8], gain: f64) {
        if (gain - 1.0).abs() <= UNITY_EPSILON {
            return;
        }
        for bytes in frame.as_chunks_mut::<2>().0 {
            let sample = i16::from_le_bytes(*bytes);
            let scaled = if gain > 1.0 {
                boosted(sample, gain.min(MUSIC_MAX))
            } else {
                self.rounding.scale(sample, gain)
            };
            *bytes = scaled.to_le_bytes();
        }
    }
}

// A partial final sample supplies the low byte. Subsequent zero samples
// affect neither the peak nor the sum, so no padded scratch buffer is needed.
fn samples(bytes: &[u8]) -> impl Iterator<Item = i16> + '_ {
    let (pairs, tail) = bytes.as_chunks::<2>();
    pairs
        .iter()
        .copied()
        .map(i16::from_le_bytes)
        .chain(tail.first().copied().map(i16::from))
}

fn peak(bytes: &[u8]) -> f64 {
    f64::from(samples(bytes).map(i16::unsigned_abs).max().unwrap_or(0))
}

// The phone's soft knee is specific to boosted music. TTS can reach 200%.
fn boosted(sample: i16, gain: f64) -> i16 {
    const PEAK: i32 = i16::MAX as i32;
    const KNEE: i32 = PEAK * 95 / 100;
    const HEADROOM: i32 = PEAK - KNEE;
    let scaled = (f64::from(sample) * gain) as i32;
    let excess = scaled.abs() - KNEE;
    if excess <= 0 {
        return scaled as i16;
    }
    let compressed = KNEE + HEADROOM * excess / (excess + HEADROOM);
    (scaled.signum() * compressed) as i16
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stereo(left: i16, right: i16) -> PcmFrame {
        let mut bytes = [0; FRAME_BYTES];
        for pair in bytes.as_chunks_mut::<4>().0 {
            pair[..2].copy_from_slice(&left.to_le_bytes());
            pair[2..].copy_from_slice(&right.to_le_bytes());
        }
        bytes
    }

    fn check_steps(frame: PcmFrame, expected: [(i16, i16); 4]) {
        let (steps, _) = frame.as_chunks::<STEP_BYTES>();
        for (block, (left, right)) in steps.iter().zip(expected) {
            assert_eq!(block, &stereo(left, right)[..STEP_BYTES]);
        }
    }

    #[test]
    fn full_scale_music_is_unmodified_and_silence_is_distinct_from_eof() {
        let mut mixer = Mixer::new(1.0, 0.08);
        assert_eq!(
            (SAMPLES_PER_CHANNEL, FRAME_BYTES, FRAME_MS),
            (960, 3840, 20)
        );
        let music = stereo(i16::MIN, i16::MAX);
        assert_eq!(mixer.mix(Some(&music), &[]), Some(music));
        assert_eq!(mixer.limited_frames(), 0);
        assert_eq!(mixer.mix(None, &[]), None);
        assert_eq!(mixer.mix(Some(&[]), &[]), None);
        assert_eq!(mixer.mix(Some(&[0]), &[]), Some([0; FRAME_BYTES]));
        assert_eq!(
            mixer.mix(None, &[Overlay::new(&[], 1.0)]),
            Some([0; FRAME_BYTES])
        );
    }

    #[test]
    fn short_inputs_pad_odd_bytes_and_peaks_outside_the_frame_are_ignored() {
        let mut mixer = Mixer::new(1.0, 1.0);
        let voice = Overlay::new(&[0xff, 0xff, 0x80], 1.0);
        let mixed = mixer.mix(Some(&[1, 0, 0xff]), &[voice]).unwrap();
        assert_eq!(mixed[..4], [0, 0, 0x7f, 1]);
        assert!(mixed[4..].iter().all(|b| *b == 0));
        let mut long = [0; FRAME_BYTES + 2];
        long[FRAME_BYTES..].copy_from_slice(&i16::MIN.to_le_bytes());
        let mixed = mixer.mix(Some(&long), &[Overlay::new(&long, 2.0)]).unwrap();
        assert_eq!(mixed, [0; FRAME_BYTES]);
        assert_eq!(mixer.limited_frames(), 0);
    }

    #[test]
    fn music_boost_has_a_soft_knee_but_speech_can_reach_double_volume() {
        for mode in [Rounding::Audioop, Rounding::Truncate] {
            let mut mixer = Mixer::new(9.0, 0.08).with_rounding(mode);
            let loud = stereo(i16::MAX, i16::MIN);
            assert_eq!(mixer.mix(Some(&loud), &[]), Some(stereo(32630, -32630)));
            let quiet = stereo(1000, -3000);
            assert_eq!(mixer.mix(Some(&quiet), &[]), Some(stereo(1500, -4500)));
            let speech = Overlay::new(&quiet, 9.0);
            assert_eq!(mixer.mix(None, &[speech]), Some(stereo(2000, -6000)));
        }
    }

    #[test]
    fn ducking_includes_the_eof_tick_then_recovers_in_four_steps() {
        let mut mixer = Mixer::new(1.0, 1.0);
        mixer.set_duck_factor(0.08);
        let music = stereo(12000, -6001);
        let speech = stereo(1000, -3000);
        // Exact quarter-frame outputs from AgentMixedAudioSource with audioop.
        check_steps(
            mixer
                .mix(Some(&music), &[Overlay::new(&speech, 1.0)])
                .unwrap(),
            [(11620, -8311), (10240, -7621), (8860, -6931), (7480, -6241)],
        );
        check_steps(
            mixer.mix(Some(&music), &[Overlay::new(&[], 1.0)]).unwrap(),
            [(5790, -2896), (5100, -2551), (4410, -2206), (3720, -1861)],
        );
        check_steps(
            mixer.mix(Some(&music), &[]).unwrap(),
            [(4065, -2033), (4410, -2206), (4755, -2378), (5100, -2551)],
        );
        for _ in 0..40 {
            mixer.mix(Some(&music), &[]);
        }
        assert_eq!(mixer.mix(Some(&music), &[]), Some(music));
    }

    #[test]
    fn deferred_eof_matches_one_inline_tick_and_never_produces_silence() {
        let mut direct = Mixer::new(1.0, 0.25);
        let music = stereo(1000, -2000);
        direct.mix(Some(&music), &[Overlay::new(&music, 1.0)]);
        let mut deferred = direct.clone();
        deferred.defer_speech_eof();
        assert_eq!(
            deferred.mix(Some(&music), &[]),
            direct.mix(Some(&music), &[Overlay::new(&[], 1.0)])
        );
        assert_eq!(
            deferred.mix(Some(&music), &[]),
            direct.mix(Some(&music), &[])
        );
        deferred.defer_speech_eof();
        assert_eq!(deferred.mix(None, &[]), None);
        assert_eq!(
            deferred.mix(Some(&music), &[]),
            direct.mix(Some(&music), &[])
        );
    }

    #[test]
    fn volume_changes_wait_for_music_and_clamp_the_target() {
        let mut mixer = Mixer::new(1.0, 0.0);
        let music = stereo(8000, -8000);
        assert_eq!(mixer.music_volume(), 1.0);
        mixer.set_music_volume(-1.0);
        assert_eq!(mixer.music_volume(), 0.0);
        let muted = Overlay::new(&music, -1.0);
        assert_eq!(mixer.mix(None, &[muted]), Some([0; FRAME_BYTES]));
        check_steps(
            mixer.mix(Some(&music), &[]).unwrap(),
            [(7000, -7000), (6000, -6000), (5000, -5000), (4000, -4000)],
        );
    }

    #[test]
    fn common_gain_precedes_rounding_and_releases_after_speech() {
        let loud = stereo(30000, -30000);
        let quiet = stereo(1000, -1000);
        for (mode, right, second, third) in [
            (Rounding::Audioop, -32001, -437, -507),
            (Rounding::Truncate, -31999, -436, -506),
        ] {
            let mut mixer = Mixer::new(1.0, 1.0).with_rounding(mode);
            let voice = Overlay::new(&loud, 2.0);
            assert_eq!(mixer.mix(Some(&loud), &[voice]), Some(stereo(31999, right)));
            assert_eq!(mixer.limited_frames(), 1);
            assert_eq!(mixer.mix(Some(&quiet), &[]), Some(stereo(436, second)));
            assert_eq!(mixer.mix(Some(&quiet), &[]), Some(stereo(506, third)));
            assert_eq!(mixer.limited_frames(), 3);
        }
    }

    #[test]
    fn multiple_voices_share_the_peak_bound_including_negative_full_scale() {
        let music = stereo(30000, -30000);
        let other = stereo(i16::MIN, i16::MAX);
        let voices = [Overlay::new(&music, 2.0), Overlay::new(&other, 0.85)];
        for (mode, left, right) in [
            (Rounding::Audioop, 16873, -16876),
            (Rounding::Truncate, 16874, -16874),
        ] {
            let mut mixer = Mixer::new(1.0, 1.0).with_rounding(mode);
            assert_eq!(mixer.mix(Some(&music), &voices), Some(stereo(left, right)));
            assert_eq!(mixer.limited_frames(), 1);
        }
    }
}
