//! Private protocol between the host and its local recognizer subprocess.
//! Ready banner, then one in-flight frame each way. Frames start with a
//! nonzero u32 request id and u32 byte length, both little-endian.
pub const READY: &[u8; 8] = b"CLV-ASR1";
pub const MAX_PCM: usize = 60 * 32_000;
pub const MAX_TEXT: usize = 16_384;
