//! Standalone Linux x86-64 launcher. util-linux setpriv may reopen host files
//! when restoring capabilities after it installs a filter. This helper must
//! only exec the pinned program or exit once file opens have been forbidden.
use std::{env, fs, io, os::unix::process::CommandExt, process::Command};

#[repr(C)]
struct Filter {
    len: u16,
    instructions: *const u64,
}

unsafe extern "C" {
    fn prctl(option: i32, ...) -> i32;
}

fn run() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let invalid = || io::Error::from(io::ErrorKind::InvalidInput);
    let file = args.next().ok_or_else(invalid)?;
    let mut child = Command::new(args.next().ok_or_else(invalid)?);
    child.args(args);
    let bytes = fs::read(file)?;
    if bytes.is_empty() || bytes.len() > 4096 * 8 || bytes.len() % 8 != 0 {
        return Err(invalid());
    }
    // One aligned native eight-byte word per Linux struct sock_filter.
    let words: Vec<u64> = bytes
        .chunks_exact(8)
        .map(|part| u64::from_ne_bytes(part.try_into().unwrap()))
        .collect();
    let filter = Filter {
        len: words.len() as u16,
        instructions: words.as_ptr(),
    };
    const PR_SET_PDEATHSIG: i32 = 1;
    const SIGKILL: usize = 9;
    const PR_SET_NO_NEW_PRIVS: i32 = 38;
    const PR_SET_SECCOMP: i32 = 22;
    const SECCOMP_MODE_FILTER: usize = 2;
    // SAFETY: Linux x86-64 prctl uses machine-word arguments. The repr(C)
    // filter and its aligned, initialized instructions remain live while
    // the kernel copies and verifies the program. The other calls use only
    // constant scalar arguments. This single-threaded helper exits on error.
    unsafe {
        if prctl(PR_SET_PDEATHSIG, SIGKILL, 0usize, 0usize, 0usize) != 0
            || prctl(PR_SET_NO_NEW_PRIVS, 1usize, 0usize, 0usize, 0usize) != 0
            || prctl(
                PR_SET_SECCOMP,
                SECCOMP_MODE_FILTER,
                &raw const filter,
                0usize,
                0usize,
            ) != 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    Err(child.exec())
}

fn main() {
    if run().is_err() {
        eprintln!("clavis-stdin: launcher failed");
        std::process::exit(125);
    }
}
