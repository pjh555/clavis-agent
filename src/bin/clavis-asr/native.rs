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

impl Model {
    pub(super) fn open(path: &Path) -> Result<Self> {
        let path = CString::new(path.as_os_str().as_bytes())?;
        // SAFETY: this dedicated process loads exactly one trusted, absolute
        // library path. Keep it mapped until process exit so function pointers
        // and ONNX's process-level cleanup callbacks remain valid.
        unsafe {
            let lib = libc::dlopen(path.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL);
            ensure!(!lib.is_null(), "failed to load Sherpa-ONNX");
            macro_rules! load {
                ($name:literal,$ty:ty) => {{
                    let p = libc::dlsym(lib, $name.as_ptr());
                    ensure!(!p.is_null(), "incomplete Sherpa-ONNX library");
                    // SAFETY: symbols and C signatures are paired explicitly
                    // below against the pinned API. This target uses POSIX dlsym.
                    std::mem::transmute::<*mut c_void, $ty>(p)
                }};
            }
            let version = load!(c"SherpaOnnxGetVersionStr", StringFn)();
            let revision = load!(c"SherpaOnnxGetGitSha1", StringFn)();
            ensure!(
                !version.is_null()
                    && !revision.is_null()
                    && CStr::from_ptr(version).to_bytes() == b"2.0.4"
                    && CStr::from_ptr(revision).to_bytes().starts_with(b"fc437bea"),
                "expected Sherpa-ONNX 2.0.4 (fc437bea)"
            );
            let create = load!(c"SherpaOnnxCreateOfflineRecognizer", Create);
            let destroy = load!(c"SherpaOnnxDestroyOfflineRecognizer", Destroy);
            let stream = load!(c"SherpaOnnxCreateOfflineStream", Stream);
            let accept = load!(c"SherpaOnnxAcceptWaveformOffline", Accept);
            let decode = load!(c"SherpaOnnxDecodeOfflineStream", Decode);
            let json = load!(c"SherpaOnnxGetOfflineStreamResultAsJson", Json);
            let free_json = load!(c"SherpaOnnxDestroyOfflineStreamResultJson", FreeJson);
            let free_stream = load!(c"SherpaOnnxDestroyOfflineStream", Destroy);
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
