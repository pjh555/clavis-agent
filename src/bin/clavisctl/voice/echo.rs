//! Optional acoustic echo reduction on the local device path only.
//! Use samples actually written to the player, never listen to the desktop.
//! The playback and recording clocks are independent, so track the sample
//! delay and reacquire it by correlation when the clocks slip.
const CAPTURE_HZ: usize = 16_000;
const PLAYBACK_HZ: usize = 24_000;
const FRAME_MS: usize = 20;
const HISTORY_MS: usize = 500;

const FRAME: usize = CAPTURE_HZ * FRAME_MS / 1_000;
const HISTORY: usize = CAPTURE_HZ * HISTORY_MS / 1_000;
const TAPS: usize = 8;
const MAX_WRITE: usize = PLAYBACK_HZ * FRAME_MS / 1_000 * std::mem::size_of::<i16>();

const _: () = {
    assert!(FRAME == 320);
    assert!(HISTORY == 8_000);
    assert!(MAX_WRITE == 960);
    assert!(PLAYBACK_HZ * 2 == CAPTURE_HZ * 3);
};

pub(super) struct Echo {
    // Zero guards allow a frame to straddle the beginning or end of a reply.
    reference: Vec<f32>,
    fir: [[f32; 24]; 2],
    samples: [f32; 24],
    partial: [u8; 6],
    used: usize,
    next: Option<usize>,
    learned: Vec<Match>,
    tail: usize,
    available: usize,
}

#[derive(Clone, Copy, Default)]
struct Match {
    offset: usize,
    gain: f32,
    score: f32, // squared normalized cross-correlation
}

fn energy(frame: &[f32]) -> f32 {
    frame.iter().map(|v| v * v).sum()
}

// Search all integer delays but subsample the dot products in the coarse
// pass. The full frame must still confirm a match before any subtraction.
fn best<const STRIDE: usize>(
    mic: &[f32; FRAME],
    reference: &[f32],
    start: usize,
    end: usize,
) -> Match {
    let mut hit = Match::default();
    let power = mic.iter().step_by(STRIDE).map(|v| v * v).sum::<f32>();
    if power < (FRAME / STRIDE) as f32 * 16.0 {
        return hit;
    }
    for offset in start..=end {
        let candidate = &reference[offset..offset + FRAME];
        let (mut dot, mut norm) = (0.0, 0.0);
        for i in (0..FRAME).step_by(STRIDE) {
            dot += mic[i] * candidate[i];
            norm += candidate[i] * candidate[i];
        }
        if norm < (FRAME / STRIDE) as f32 * 16.0 {
            continue;
        }
        let score = dot * dot / (power * norm);
        let gain = dot / norm;
        if score > hit.score && gain.abs() <= 3.0 {
            hit = Match {
                offset,
                gain,
                score,
            };
        }
    }
    hit
}

impl Echo {
    pub(super) fn new() -> Self {
        Self {
            reference: vec![0.0; HISTORY + FRAME * 2],
            fir: [kernel(12.), kernel(13.5)],
            samples: [0.; 24],
            partial: [0; 6],
            used: 0,
            next: None,
            learned: Vec::with_capacity(TAPS),
            tail: 0,
            available: 0,
        }
    }

    pub(super) fn reset(&mut self) {
        self.reference.fill(0.0);
        self.samples.fill(0.0);
        self.partial.fill(0);
        self.used = 0;
        self.next = None;
        self.tail = 0;
        self.available = 0;
        self.learned.clear();
    }

    pub(super) fn playback(&mut self, bytes: &[u8]) {
        for chunk in bytes.chunks(MAX_WRITE) {
            let count = (self.used + chunk.len()) / 6 * 2;
            let end = FRAME + HISTORY;
            self.reference.copy_within(FRAME + count..end, FRAME);
            let mut cursor = end - count;
            self.next = self.next.and_then(|pos| pos.checked_sub(count));
            self.learned.retain_mut(|tap| {
                if tap.offset < count {
                    return false;
                }
                tap.offset -= count;
                true
            });
            self.tail = HISTORY;
            self.available = (self.available + count).min(HISTORY);
            // A short write can even split one PCM16 sample. Convert three
            // 24 kHz samples to two 16 kHz low-pass filtered reference samples.
            for &byte in chunk {
                self.partial[self.used] = byte;
                self.used += 1;
                if self.used == 6 {
                    let [a, b, c, d, e, f] = self.partial;
                    let [a, b, c] =
                        [[a, b], [c, d], [e, f]].map(|s| f32::from(i16::from_le_bytes(s)));
                    self.samples.copy_within(3.., 0);
                    self.samples[21..].copy_from_slice(&[a, b, c]);
                    for (i, taps) in self.fir.iter().enumerate() {
                        self.reference[cursor + i] =
                            self.samples.iter().zip(taps).map(|(x, h)| x * h).sum();
                    }
                    cursor += 2;
                    self.used = 0;
                }
            }
        }
    }

    pub(super) fn capture(&mut self, pcm: &mut [u8; FRAME * 2]) {
        if self.tail == 0 {
            return;
        }
        self.tail -= FRAME;
        self.reduce(pcm);
        if self.tail == 0 {
            // Keep any first byte of a sample across a long mid-write stall.
            let half = (!self.used.is_multiple_of(2)).then(|| self.partial[self.used - 1]);
            self.reset();
            if let Some(byte) = half {
                self.partial[0] = byte;
                self.used = 1;
            }
        }
    }

    fn reduce(&mut self, pcm: &mut [u8; FRAME * 2]) {
        let pairs = pcm.as_chunks_mut::<2>().0;
        let mut mic: [f32; FRAME] =
            std::array::from_fn(|i| f32::from(i16::from_le_bytes(pairs[i])));
        let original = energy(&mic);
        let mut predicted = mic;
        for tap in &mut self.learned {
            remove(&mut predicted, &self.reference, *tap);
            tap.offset += FRAME;
        }
        self.learned.retain(|tap| tap.offset <= HISTORY + 2 * FRAME);
        let previous = energy(&predicted);
        if previous < original * 0.002 {
            self.next = self.next.map(|pos| pos + FRAME);
            write(pairs, &predicted);
            return;
        }
        if original < FRAME as f32 * 16.0 {
            self.next = None;
            return;
        }
        let Some(mut hit) = self.locate(&mic) else {
            if previous < original * 0.96 {
                write(pairs, &predicted);
            }
            return;
        };
        let direct = hit.offset;
        self.next = Some(direct + FRAME);
        // Fit the direct path and up to seven other taps. Only search a
        // short neighborhood (10 ms of early reflections and 0.5 ms ahead).
        let mut taps = [Match::default(); TAPS];
        let mut count = 0;
        for step in 0..TAPS {
            remove(&mut mic, &self.reference, hit);
            taps[step] = hit;
            count = step + 1;
            // Refit the accumulated taps to account for correlated reflections.
            for _ in 0..3 {
                for tap in &mut taps[..count] {
                    let correction = self.search(&mic, tap.offset, 0, 0);
                    tap.gain += correction.gain;
                    remove(&mut mic, &self.reference, correction);
                }
            }
            if step + 1 == TAPS
                || energy(&mic) <= original * 0.0001
                || (step == 0 && hit.score < 0.62)
            {
                break;
            }
            hit = self.search(&mic, direct, 160, 8);
            if hit.score < 0.06 {
                break;
            }
        }
        let residual = energy(&mic);
        // Learn only a strong fit (>26 dB reduction). Prefer the learned
        // path during possible double talk to avoid fitting the near voice.
        if residual < original * 0.0025 {
            self.learned.clear();
            self.learned.extend_from_slice(&taps[..count]);
            for tap in &mut self.learned {
                tap.offset += FRAME;
            }
        } else if previous < original * 0.99 && previous < residual * 5.0 {
            mic = predicted;
        }
        write(pairs, &mic);
    }

    fn search(&self, mic: &[f32; FRAME], center: usize, before: usize, after: usize) -> Match {
        best::<1>(
            mic,
            &self.reference,
            center.saturating_sub(before),
            (center + after).min(FRAME + HISTORY),
        )
    }

    fn locate(&mut self, mic: &[f32; FRAME]) -> Option<Match> {
        if let Some(pos) = self.next.take() {
            let tracked = self.search(mic, pos, 4, 4);
            if tracked.score >= 0.88 {
                return Some(tracked);
            }
        }
        let coarse = best::<4>(
            mic,
            &self.reference,
            HISTORY - self.available,
            FRAME + HISTORY,
        );
        if coarse.score < 0.32 {
            return None;
        }
        // Require a dominant match on acquisition, and always verify it at
        // full resolution. Unrelated near-end speech should pass through.
        let hit = self.search(mic, coarse.offset, 4, 4);
        (hit.score >= 0.50).then_some(hit)
    }
}

fn write(pairs: &mut [[u8; 2]], mic: &[f32; FRAME]) {
    for (sample, value) in pairs.iter_mut().zip(mic) {
        *sample = (value.round() as i16).to_le_bytes();
    }
}

fn remove(mic: &mut [f32; FRAME], reference: &[f32], tap: Match) {
    for (sample, echo) in mic.iter_mut().zip(&reference[tap.offset..]) {
        *sample -= tap.gain * echo;
    }
}

// A two-phase low pass filter. Adjacent output samples are 1.5 input
// samples apart. Its constant group delay is included in delay tracking.
fn kernel(center: f32) -> [f32; 24] {
    use std::f32::consts::PI;
    let mut taps = std::array::from_fn(|i| {
        let x = PI * (i as f32 - center);
        let sinc = if x == 0. {
            0.625
        } else {
            (x * 0.625).sin() / x
        };
        sinc * (1. - (2. * PI * i as f32 / 23.).cos())
    });
    let sum = taps.iter().sum::<f32>();
    taps.iter_mut().for_each(|v| *v /= sum);
    taps
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f64::consts::TAU;

    // Independent evaluations at the speaker and microphone rates. The
    // microphone fixture never uses the filter's own resampler or history.
    fn far(t: f64) -> f64 {
        if t < 0. {
            return 0.;
        }
        4100. * (TAU * (242. + 200. * t) * t).sin()
            + 2600. * (TAU * (874. + 117. * t) * t).sin()
            + 1800. * (TAU * (2400. - 507. * t) * t).sin()
            + 1500. * (TAU * (1793. + 529. * t) * t).sin()
    }

    fn playback(j: usize) -> Vec<u8> {
        (0..480)
            .flat_map(|i| (far((j * 480 + i) as f64 / 24000.) as i16).to_le_bytes())
            .collect()
    }

    fn signal(f: impl Fn(usize) -> f64) -> [u8; 640] {
        let mut pcm = [0; 640];
        for (i, pair) in pcm.as_chunks_mut::<2>().0.iter_mut().enumerate() {
            *pair = (f(i) as i16).to_le_bytes();
        }
        pcm
    }

    #[test]
    fn delayed_echo_reflection_and_double_talk() {
        let mut filter = Echo::new();
        let mut input_power = 0.;
        let mut echo_power = 0.;
        let mut speech_power = 0.;
        let mut speech_error = 0.;
        let mut dot = 0.;
        for j in 0..47 {
            // Vary the transport chunking, including odd byte counts.
            for part in playback(j).chunks(113) {
                filter.playback(part);
            }
            let t = |i: usize| (j * FRAME + i) as f64 / 16000.;
            let mic = |i| {
                let delayed = t(i) - 0.10725;
                0.61 * far(delayed) - 0.14 * far(delayed - 0.0035)
            };
            let human = |i| {
                if j >= 30 {
                    1880. * (TAU * (319. + 90. * t(i)) * t(i)).sin()
                        + 900. * (TAU * 1437. * t(i)).sin()
                } else {
                    0.
                }
            };
            let mut frame = signal(|i| mic(i) + human(i));
            filter.capture(&mut frame);
            for (i, pair) in frame.as_chunks::<2>().0.iter().enumerate() {
                let s = f64::from(i16::from_le_bytes(*pair));
                if j < 30 {
                    input_power += mic(i).powi(2);
                    echo_power += s.powi(2);
                } else {
                    speech_power += human(i).powi(2);
                    speech_error += (s - human(i)).powi(2);
                    dot += s * human(i);
                }
            }
        }
        let erle = 10. * (input_power / echo_power).log10();
        let snr = 10. * (speech_power / speech_error).log10();
        let gain = dot / speech_power;
        eprintln!(
            "echo return loss enhancement {erle:.2} dB, simultaneous user SNR {snr:.2} dB, gain {gain:.3}"
        );
        assert!(erle > 22.);
        assert!(snr > 10.);
        assert!((0.90..1.10).contains(&gain));
    }

    #[test]
    fn reacquires_when_delay_and_polarity_change() {
        let mut filter = Echo::new();
        for j in 0..30 {
            filter.playback(&playback(j));
            let (delay, gain) = if j < 15 {
                (0.0735, 0.53)
            } else {
                (0.18425, -0.77)
            };
            let mut frame = signal(|i| {
                let t = (j * FRAME + i) as f64 / 16000.;
                gain * far(t - delay)
            });
            filter.capture(&mut frame);
            if j == 12 || j == 20 {
                let power = frame
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .map(|x| f32::from(i16::from_le_bytes(*x)).powi(2))
                    .sum::<f32>();
                assert!(
                    (power / FRAME as f32).sqrt() < 100.,
                    "no delay lock at frame {j}"
                );
            }
        }
    }

    #[test]
    fn interruption_and_stale_reference_leave_capture_unchanged() {
        let mut filter = Echo::new();
        let original = signal(|i| far(i as f64 / 16000.));
        let mut frame = original;
        filter.capture(&mut frame);
        assert_eq!(frame, original);
        filter.playback(&playback(0));
        filter.playback(&[1, 2, 3]);
        filter.reset();
        filter.capture(&mut frame);
        assert_eq!(frame, original);
        assert_eq!(filter.used, 0);
        assert!(filter.learned.is_empty());
        filter.playback(&playback(0));
        for _ in 0..25 {
            filter.capture(&mut [0; 640]);
        }
        assert_eq!(filter.tail, 0);
        filter.capture(&mut frame);
        assert_eq!(frame, original);
    }

    #[test]
    fn odd_writes_keep_the_same_bounded_playback_history() {
        let mut one = Echo::new();
        let mut fragmented = Echo::new();
        for j in 0..40 {
            let bytes = playback(j);
            one.playback(&bytes);
            for piece in bytes.chunks(53) {
                fragmented.playback(piece);
            }
        }
        assert_eq!(one.reference.len(), HISTORY + FRAME * 2);
        assert_eq!(one.reference, fragmented.reference);
        let mut mic = signal(|i| (TAU * 6781. * i as f64 / 16000.).sin() * 2800.);
        let original = mic;
        fragmented.capture(&mut mic);
        assert_eq!(original, mic);
    }
}
