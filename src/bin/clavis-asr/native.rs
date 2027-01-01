//! Minimal projection of the pinned Linux x86-64 Sherpa-ONNX C ABI.
//! https://github.com/k2-fsa/sherpa-onnx/blob/v2.0.4/sherpa-onnx/c-api/c-api.h
//! Check the version and source revision BEFORE passing configuration bytes.
//! The host must trust the library and its dependencies, including initializers.
use anyhow::{Context, Result, ensure};
use std::{
    ffi::{CStr, CString, c_char, c_void},
    mem::{align_of, offset_of, size_of},
    os::unix::ffi::OsStrExt,
    path::Path,
};

type Handle = *const c_void;
type StringFn = unsafe extern "C" fn() -> *const c_char;
type Create = unsafe extern "C" fn(*const Config) -> Handle;
type Destroy = unsafe extern "C" fn(Handle);
type Stream = unsafe extern "C" fn(Handle) -> Handle;
type Accept = unsafe extern "C" fn(Handle, i32, *const f32, i32);
type Decode = unsafe extern "C" fn(Handle, Handle);
type Json = unsafe extern "C" fn(Handle) -> *const c_char;
type FreeJson = unsafe extern "C" fn(*const c_char);

// The unused fields in SherpaOnnxOfflineRecognizerConfig are initialized
// to all-zero bytes, as specified by the upstream C API. All used pointers
// are static strings. Offsets measured with offsetof against the release header.
#[repr(C)]
struct Config {
    rate: i32,
    dim: i32,
    transducer: [u8; 24],
    paraformer: *const c_char,
    unused_models: [u8; 64],
    tokens: *const c_char,
    threads: i32,
    debug: i32,
    provider: *const c_char,
    model_type: *const c_char,
    unused_options: [u8; 408],
    decoding_method: *const c_char,
    unused_decoder: [u8; 88],
}

const _: () = {
    assert!(size_of::<Config>() == 640 && align_of::<Config>() == 8);
    assert!(offset_of!(Config, rate) == 0 && offset_of!(Config, dim) == 4);
    assert!(offset_of!(Config, paraformer) == 32);
    assert!(offset_of!(Config, tokens) == 104);
    assert!(offset_of!(Config, threads) == 112 && offset_of!(Config, debug) == 116);
    assert!(offset_of!(Config, provider) == 120 && offset_of!(Config, model_type) == 128);
    assert!(offset_of!(Config, decoding_method) == 544);
};
const CONFIG: Config = Config {
    rate: 16000,
    dim: 80,
    transducer: [0; 24],
    paraformer: c"model.int8.onnx".as_ptr(),
    unused_models: [0; 64],
    tokens: c"tokens.txt".as_ptr(),
    threads: 2,
    debug: 0,
    provider: c"cpu".as_ptr(),
    model_type: c"paraformer".as_ptr(),
    unused_options: [0; 408],
    decoding_method: c"greedy_search".as_ptr(),
    unused_decoder: [0; 88],
};

pub(super) struct Model {
    handle: Handle,
    destroy: Destroy,
    stream: Stream,
    accept: Accept,
    decode: Decode,
    json: Json,
    free_json: FreeJson,
    free_stream: Destroy,
}

macro_rules! load {
    ($lib:expr,$name:literal,$ty:ty) => {{
        let p = libc::dlsym($lib, $name.as_ptr());
        ensure!(!p.is_null(), "incomplete Sherpa-ONNX library");
        // SAFETY: symbols and C signatures are paired explicitly
        // below against the pinned API. This target uses POSIX dlsym.
        std::mem::transmute::<*mut c_void, $ty>(p)
    }};
}

fn library(path: &Path) -> Result<*mut c_void> {
    let path = CString::new(path.as_os_str().as_bytes())?;
    // SAFETY: this dedicated process loads exactly one trusted, absolute
    // library path. Keep it mapped until process exit so function pointers
    // and ONNX's process-level cleanup callbacks remain valid.
    unsafe {
        let lib = libc::dlopen(path.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL);
        ensure!(!lib.is_null(), "failed to load Sherpa-ONNX");
        let version = load!(lib, c"SherpaOnnxGetVersionStr", StringFn)();
        let revision = load!(lib, c"SherpaOnnxGetGitSha1", StringFn)();
        ensure!(
            !version.is_null()
                && !revision.is_null()
                && CStr::from_ptr(version).to_bytes() == b"2.0.4"
                && CStr::from_ptr(revision).to_bytes().starts_with(b"fc437bea"),
            "expected Sherpa-ONNX 2.0.4 (fc437bea)"
        );
        Ok(lib)
    }
}
impl Model {
    pub(super) fn open(path: &Path) -> Result<Self> {
        let lib = library(path)?;
        // SAFETY: function types and the pinned ABI are checked in library().
        unsafe {
            let create = load!(lib, c"SherpaOnnxCreateOfflineRecognizer", Create);
            let destroy = load!(lib, c"SherpaOnnxDestroyOfflineRecognizer", Destroy);
            let stream = load!(lib, c"SherpaOnnxCreateOfflineStream", Stream);
            let accept = load!(lib, c"SherpaOnnxAcceptWaveformOffline", Accept);
            let decode = load!(lib, c"SherpaOnnxDecodeOfflineStream", Decode);
            let json = load!(lib, c"SherpaOnnxGetOfflineStreamResultAsJson", Json);
            let free_json = load!(lib, c"SherpaOnnxDestroyOfflineStreamResultJson", FreeJson);
            let free_stream = load!(lib, c"SherpaOnnxDestroyOfflineStream", Destroy);
            let handle = create(&CONFIG);
            ensure!(!handle.is_null(), "failed to create offline recognizer");
            Ok(Self {
                handle,
                destroy,
                stream,
                accept,
                decode,
                json,
                free_json,
                free_stream,
            })
        }
    }

    pub(super) fn recognize(&mut self, samples: &[f32]) -> Result<String> {
        let n = i32::try_from(samples.len())?;
        // SAFETY: each utterance owns a fresh stream on a live recognizer.
        // The slice stays live through synchronous decoding. Copy the result
        // before releasing the native JSON and stream, each exactly once.
        let bytes = unsafe {
            let stream = (self.stream)(self.handle);
            ensure!(!stream.is_null(), "failed to create offline stream");
            (self.accept)(stream, 16000, samples.as_ptr(), n);
            (self.decode)(self.handle, stream);
            let data = (self.json)(stream);
            let bytes = if data.is_null() {
                None
            } else {
                let s = CStr::from_ptr(data).to_bytes();
                let result = (s.len() <= 262144).then(|| s.to_vec());
                (self.free_json)(data);
                result
            };
            (self.free_stream)(stream);
            bytes.context("missing or oversized recognition result")?
        };
        let result: serde_json::Value = serde_json::from_slice(&bytes)?;
        Ok(result["text"]
            .as_str()
            .context("missing recognition text")?
            .trim()
            .to_owned())
    }
}
impl Drop for Model {
    fn drop(&mut self) {
        // SAFETY: open returned a non-null owned recognizer, never shared.
        unsafe { (self.destroy)(self.handle) };
    }
}

// SherpaOnnxOfflineTtsConfig v2.0.4. Unused model configurations are zeroed.
#[repr(C)]
struct TtsConfig {
    model: *const c_char,
    lexicon: *const c_char,
    tokens: *const c_char,
    data: *const c_char,
    noise: f32,
    width: f32,
    length: f32,
    dict: *const c_char,
    threads: i32,
    debug: i32,
    provider: *const c_char,
    other: [u8; 352],
    fsts: *const c_char,
    sentences: i32,
    fars: *const c_char,
    silence: f32,
}
#[repr(C)]
struct Audio {
    samples: *const f32,
    n: i32,
    rate: i32,
}
const _: () = {
    assert!(size_of::<TtsConfig>() == 456 && offset_of!(TtsConfig, threads) == 56);
    assert!(offset_of!(TtsConfig, provider) == 64 && offset_of!(TtsConfig, fsts) == 424);
    assert!(offset_of!(TtsConfig, silence) == 448 && size_of::<Audio>() == 16);
};
pub(super) fn speak(path: &Path, text: &str) -> Result<Vec<u8>> {
    type Init = unsafe extern "C" fn(*const TtsConfig) -> Handle;
    type Generate = unsafe extern "C" fn(Handle, *const c_char, i32, f32) -> *const Audio;
    type Free = unsafe extern "C" fn(*const Audio);
    let lib = library(path)?;
    let text = CString::new(text)?;
    // SAFETY: null is valid for all unused pointers in this C configuration.
    let mut cfg: TtsConfig = unsafe { std::mem::zeroed() };
    cfg.model = c"vits-aishell3.onnx".as_ptr();
    cfg.lexicon = c"lexicon.txt".as_ptr();
    cfg.tokens = c"tokens.txt".as_ptr();
    cfg.provider = c"cpu".as_ptr();
    cfg.threads = 2;
    cfg.sentences = 1;
    cfg.noise = 0.667;
    cfg.width = 0.8;
    cfg.length = 1.;
    cfg.silence = 1.;
    cfg.fsts = c"phone.fst,date.fst,number.fst".as_ptr();
    // SAFETY: all symbols use the pinned ABI. Copy samples while the audio
    // and its owning synthesizer are alive. Never retain a native pointer.
    let (samples, rate) = unsafe {
        let init = load!(lib, c"SherpaOnnxCreateOfflineTts", Init);
        let generate = load!(lib, c"SherpaOnnxOfflineTtsGenerate", Generate);
        let free = load!(lib, c"SherpaOnnxDestroyOfflineTtsGeneratedAudio", Free);
        let destroy = load!(lib, c"SherpaOnnxDestroyOfflineTts", Destroy);
        let engine = init(&cfg);
        ensure!(!engine.is_null(), "VITS initialization failed");
        let raw = generate(engine, text.as_ptr(), 0, 1.);
        let result = raw.as_ref().and_then(|a| {
            if a.samples.is_null()
                || !(8000..=48000).contains(&a.rate)
                || !(1..=90 * a.rate).contains(&a.n)
            {
                return None;
            }
            Some((
                std::slice::from_raw_parts(a.samples, a.n as usize).to_vec(),
                a.rate as usize,
            ))
        });
        if !raw.is_null() {
            free(raw)
        }
        destroy(engine);
        result.context("VITS invalid output")?
    };
    let count = samples.len() * 24000 / rate;
    let mut pcm = Vec::with_capacity(count * 2);
    for i in 0..count {
        let k = i * rate / 24000;
        let t = (i * rate % 24000) as f32 / 24000.;
        let x = samples[k] * (1. - t) + samples[(k + 1).min(samples.len() - 1)] * t;
        ensure!(x.is_finite(), "nonfinite audio");
        pcm.extend(((x.clamp(-1., 1.) * 32767.) as i16).to_le_bytes());
    }
    Ok(pcm)
}
