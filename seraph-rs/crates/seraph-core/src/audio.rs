//! Native audio RMS calculation, WAV PCM16 framing, and platform audio controller trait.

use thiserror::Error;

#[derive(Debug, Error)]
pub enum AudioError {
    #[error("invalid wav data: {0}")]
    InvalidWav(String),
    #[error("audio device unavailable: {0}")]
    DeviceUnavailable(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DecodedPcm {
    pub sample_rate: u32,
    pub channels: u16,
    pub samples: Vec<i16>,
}

/// Cross-platform native audio I/O boundary (implemented by Swift AVAudioEngine on macOS
/// and Rust cpal on Linux; WebView never touches microphone or audio output hardware).
pub trait AudioController: Send + Sync {
    fn start_capture(&self) -> Result<(), AudioError>;
    fn stop_capture(&self) -> Result<Vec<u8>, AudioError>;
    fn play_wav(&self, wav_bytes: &[u8]) -> Result<(), AudioError>;
    fn barge_in(&self);
    fn current_rms(&self) -> f32;
}

pub fn compute_rms_f32(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f64 = samples
        .iter()
        .map(|&s| {
            let v = if s.is_finite() { f64::from(s) } else { 0.0 };
            v * v
        })
        .sum();
    ((sum_sq / samples.len() as f64).sqrt() as f32).clamp(0.0, 1.0)
}

pub fn compute_rms_i16(samples: &[i16]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f64 = samples
        .iter()
        .map(|&s| {
            let norm = f64::from(s) / 32768.0;
            norm * norm
        })
        .sum();
    ((sum_sq / samples.len() as f64).sqrt() as f32).clamp(0.0, 1.0)
}

pub fn encode_wav_pcm16_mono(samples: &[i16], sample_rate: u32) -> Vec<u8> {
    let data_bytes = (samples.len() * 2) as u32;
    let riff_size = 36u32.saturating_add(data_bytes);
    let byte_rate = sample_rate.saturating_mul(2);

    let mut out = Vec::with_capacity(44 + samples.len() * 2);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&riff_size.to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes()); // PCM chunk size
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM format
    out.extend_from_slice(&1u16.to_le_bytes()); // Mono
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes()); // Block align
    out.extend_from_slice(&16u16.to_le_bytes()); // Bits per sample
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_bytes.to_le_bytes());
    for sample in samples {
        out.extend_from_slice(&sample.to_le_bytes());
    }
    out
}

pub fn decode_wav_pcm16(bytes: &[u8]) -> Result<DecodedPcm, AudioError> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err(AudioError::InvalidWav("missing RIFF/WAVE header".into()));
    }
    let mut pos = 12usize;
    let mut sample_rate = 0u32;
    let mut channels = 0u16;
    let mut bits_per_sample = 0u16;
    let mut data_slice: Option<&[u8]> = None;

    while pos + 8 <= bytes.len() {
        let chunk_id = &bytes[pos..pos + 4];
        let chunk_len = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]) as usize;
        pos += 8;
        if pos + chunk_len > bytes.len() {
            return Err(AudioError::InvalidWav("truncated chunk".into()));
        }
        if chunk_id == b"fmt " {
            if chunk_len < 16 {
                return Err(AudioError::InvalidWav("fmt chunk too short".into()));
            }
            let audio_fmt = u16::from_le_bytes([bytes[pos], bytes[pos + 1]]);
            if audio_fmt != 1 {
                return Err(AudioError::InvalidWav(format!("unsupported format {audio_fmt}")));
            }
            channels = u16::from_le_bytes([bytes[pos + 2], bytes[pos + 3]]);
            sample_rate = u32::from_le_bytes([
                bytes[pos + 4],
                bytes[pos + 5],
                bytes[pos + 6],
                bytes[pos + 7],
            ]);
            bits_per_sample = u16::from_le_bytes([bytes[pos + 14], bytes[pos + 15]]);
        } else if chunk_id == b"data" {
            data_slice = Some(&bytes[pos..pos + chunk_len]);
        }
        pos += chunk_len + (chunk_len % 2);
    }

    if sample_rate == 0 || channels == 0 || bits_per_sample != 16 {
        return Err(AudioError::InvalidWav("unsupported PCM16 parameters".into()));
    }
    let data = data_slice.ok_or_else(|| AudioError::InvalidWav("missing data chunk".into()))?;
    let mut samples = Vec::with_capacity(data.len() / 2);
    for pair in data.chunks_exact(2) {
        samples.push(i16::from_le_bytes([pair[0], pair[1]]));
    }
    Ok(DecodedPcm {
        sample_rate,
        channels,
        samples,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rms_computes_bounded_values() {
        assert_eq!(compute_rms_f32(&[]), 0.0);
        assert!((compute_rms_f32(&[0.5, -0.5]) - 0.5).abs() < 1e-5);
        assert_eq!(compute_rms_f32(&[2.0, -2.0]), 1.0);
        assert!(compute_rms_i16(&[16384, -16384]) > 0.49);
    }

    #[test]
    fn wav_pcm16_roundtrip() {
        let input = vec![0i16, 1200, -1200, 32767, -32768];
        let wav = encode_wav_pcm16_mono(&input, 16000);
        let decoded = decode_wav_pcm16(&wav).expect("decode");
        assert_eq!(decoded.sample_rate, 16000);
        assert_eq!(decoded.channels, 1);
        assert_eq!(decoded.samples, input);
    }
}
