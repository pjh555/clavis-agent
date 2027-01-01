//! Linux syscall allowlists. Only namespaced Cargo checks may create child
//! processes. No external sockets, io_uring or privilege escalation operations.
use anyhow::{Context, Result};
use rustix::fs::{MemfdFlags, SealFlags, fcntl_add_seals, memfd_create};
use std::{fs::File, io::Write};
pub(super) fn sealed(bytes: &[u8]) -> Result<File> {
    let mut filter = File::from(
        memfd_create(
            "clavis-sealed",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )
        .context("cannot allocate sealed memory file")?,
    );
    filter.write_all(bytes)?;
    fcntl_add_seals(
        &filter,
        SealFlags::SEAL | SealFlags::WRITE | SealFlags::GROW | SealFlags::SHRINK,
    )
    .context("cannot seal memory file")?;
    Ok(filter)
}
pub(super) enum Mode {
    Readonly,
    Compiler,
    Cargo,
    Stdin,
}

// Linux x86_64 seccomp_data, native little-endian BPF instruction encoding.
// The filter rejects other ABIs. Only the exact native syscall IDs below
// match, including when a compat syscall uses different argument layouts.
pub(super) fn policy(mode: Mode) -> Vec<u8> {
    let cargo = matches!(mode, Mode::Cargo);
    let compiler = matches!(mode, Mode::Compiler | Mode::Cargo);
    let stdin = matches!(mode, Mode::Stdin);
    use libc::*;
    const X86_64: u32 = 0xc000_003e;
    const NR: u32 = 0;
    const ARCH: u32 = 4;
    const ARG0: u32 = 16;
    const ARG1: u32 = 24;
    const ARG2: u32 = 32;
    const ARG3: u32 = 40;
    const LD: u32 = BPF_LD | BPF_W | BPF_ABS;
    const JEQ: u32 = BPF_JMP | BPF_JEQ | BPF_K;
    const JSET: u32 = BPF_JMP | BPF_JSET | BPF_K;
    const RET: u32 = BPF_RET | BPF_K;
    const ALLOW: u32 = SECCOMP_RET_ALLOW;
    const DENY: u32 = SECCOMP_RET_ERRNO | EPERM as u32;
    // O_TMPFILE includes O_DIRECTORY. Keep ordinary directory reads possible.
    const MUTATING_OPEN: u32 =
        (O_ACCMODE | O_CREAT | O_TRUNC | O_APPEND | (O_TMPFILE & !O_DIRECTORY)) as u32;

    let mut bytes = Vec::new();
    let mut emit = |op: u32, yes: u8, no: u8, arg: u32| {
        bytes.extend_from_slice(&(op as u16).to_ne_bytes());
        bytes.extend_from_slice(&[yes, no]);
        bytes.extend_from_slice(&arg.to_ne_bytes());
    };
    emit(LD, 0, 0, ARCH);
    emit(JEQ, 1, 0, X86_64);
    emit(RET, 0, 0, SECCOMP_RET_KILL_PROCESS);
    emit(LD, 0, 0, NR);
    if compiler {
        // The compiler requires pthreads. clone3 stores flags behind a pointer.
        // Return ENOSYS so libc can use clone with its flags in a register.
        emit(JEQ, 0, 1, SYS_clone3 as u32);
        emit(RET, 0, 0, SECCOMP_RET_ERRNO | ENOSYS as u32);
        if !cargo {
            for syscall in [
                SYS_landlock_create_ruleset,
                SYS_landlock_add_rule,
                SYS_landlock_restrict_self,
            ] {
                emit(JEQ, 0, 1, syscall as u32);
                emit(RET, 0, 0, ALLOW);
            }
        }
        if cargo {
            // Permit processes in the existing namespaces only. clone3 is
            // unavailable, so namespace creation flags are directly visible.
            emit(JEQ, 0, 4, SYS_clone as u32);
            emit(LD, 0, 0, ARG0);
            emit(
                JSET,
                0,
                1,
                (CLONE_NEWUSER
                    | CLONE_NEWNS
                    | CLONE_NEWNET
                    | CLONE_NEWPID
                    | CLONE_NEWUTS
                    | CLONE_NEWIPC
                    | CLONE_NEWCGROUP
                    | CLONE_PTRACE
                    | CLONE_UNTRACED) as u32,
            );
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
            // std::process::Child::wait_with_output toggles O_NONBLOCK
            // while draining child pipes. Keep other ioctls unavailable.
            emit(JEQ, 0, 4, SYS_ioctl as u32);
            emit(LD, 0, 0, ARG1);
            emit(JEQ, 1, 0, FIONBIO as u32);
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
            // Rust's spawn handshake uses an anonymous pair. No named
            // socket, bind, connect, accept or network namespace access.
            emit(JEQ, 0, 4, SYS_socketpair as u32);
            emit(LD, 0, 0, ARG0);
            emit(JEQ, 1, 0, AF_UNIX as u32);
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
            // send() on the anonymous pair must not address another peer.
            const ARG4: u32 = 48;
            emit(JEQ, 0, 6, SYS_sendto as u32);
            emit(LD, 0, 0, ARG4);
            emit(JEQ, 0, 2, 0);
            emit(LD, 0, 0, ARG4 + 4);
            emit(JEQ, 1, 0, 0);
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
            for syscall in [
                SYS_fork,
                SYS_recvfrom,
                SYS_vfork,
                SYS_wait4,
                SYS_waitid,
                SYS_getpgrp,
                SYS_setpgid,
                SYS_getpgid,
                SYS_kill,
                SYS_tgkill,
                SYS_chdir,
                SYS_fchdir,
                SYS_umask,
                SYS_dup,
                SYS_dup2,
                SYS_dup3,
                SYS_close_range,
                SYS_fcntl,
                SYS_flock,
                SYS_chmod,
                SYS_fchmod,
                SYS_fchmodat,
                SYS_link,
                SYS_linkat,
                SYS_symlink,
                SYS_symlinkat,
                SYS_truncate,
                SYS_utimensat,
                SYS_copy_file_range,
                SYS_sendfile,
                SYS_getdents,
                SYS_select,
                SYS_pselect6,
                SYS_sysinfo,
                SYS_times,
                SYS_epoll_create1,
                SYS_epoll_ctl,
                SYS_epoll_wait,
                SYS_eventfd2,
                SYS_sched_getparam,
            ] {
                emit(JEQ, 0, 1, syscall as u32);
                emit(RET, 0, 0, ALLOW);
            }
        } else {
            // Allow only a conventional thread sharing its address space,
            // descriptor table, signal handlers and filesystem state.
            const THREAD: u32 =
                (CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD) as u32;
            const OPTIONAL: u32 = (CLONE_SYSVSEM
                | CLONE_SETTLS
                | CLONE_PARENT_SETTID
                | CLONE_CHILD_CLEARTID
                | CLONE_CHILD_SETTID) as u32;
            emit(JEQ, 0, 5, SYS_clone as u32);
            emit(LD, 0, 0, ARG0);
            emit(BPF_ALU | BPF_AND | BPF_K, 0, 0, !OPTIONAL);
            emit(JEQ, 0, 1, THREAD);
            emit(RET, 0, 0, ALLOW);
            emit(RET, 0, 0, DENY);
        }
        // Rustc materializes metadata under the disposable working directory.
        // The Landlock variant separately constrains access to files by path.
        for syscall in [
            SYS_pipe,
            SYS_pipe2,
            SYS_openat,
            SYS_write,
            SYS_writev,
            SYS_pwrite64,
            SYS_ftruncate,
            SYS_rename,
            SYS_renameat,
            SYS_renameat2,
            SYS_mkdir,
            SYS_mkdirat,
            SYS_unlink,
            SYS_unlinkat,
            SYS_rmdir,
            SYS_fsync,
            SYS_fdatasync,
        ] {
            emit(JEQ, 0, 1, syscall as u32);
            emit(RET, 0, 0, ALLOW);
        }
    } else {
        if !stdin {
            // Only openat with read-only flags. Do not allow openat2, whose flags
            // are behind a pointer and cannot be inspected by classic BPF.
            emit(JEQ, 0, 4, SYS_openat as u32);
            emit(LD, 0, 0, ARG2);
            emit(JSET, 0, 1, MUTATING_OPEN);
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
        }
        // Allow output to the two pipes only. No dup, fcntl duplication,
        // descriptor-passing sockets or io_uring operations are permitted.
        emit(JEQ, 1, 0, SYS_write as u32);
        emit(JEQ, 0, 5, SYS_writev as u32);
        emit(LD, 0, 0, ARG0);
        emit(JEQ, 2, 0, 1);
        emit(JEQ, 1, 0, 2);
        emit(RET, 0, 0, DENY);
        emit(RET, 0, 0, ALLOW);
    }
    if compiler {
        emit(JEQ, 0, 4, SYS_fcntl as u32);
        emit(LD, 0, 0, ARG1);
        emit(JEQ, 0, 1, F_SETFL as u32);
        emit(RET, 0, 0, ALLOW);
        emit(LD, 0, 0, NR);
    }
    emit(JEQ, 0, 6, SYS_fcntl as u32);
    emit(LD, 0, 0, ARG1);
    emit(JEQ, 3, 0, F_GETFD as u32);
    emit(JEQ, 2, 0, F_GETFL as u32);
    emit(JEQ, 1, 0, F_SETFD as u32);
    emit(RET, 0, 0, DENY);
    emit(RET, 0, 0, ALLOW);
    if !stdin {
        // setpriv installs the filter before its capability housekeeping
        // and parent death signal. It must not regain privileges or switch IDs.
        emit(JEQ, 0, 6, SYS_prctl as u32);
        emit(LD, 0, 0, ARG0);
        emit(JEQ, 3, 0, PR_SET_KEEPCAPS as u32);
        emit(JEQ, 2, 0, PR_SET_PDEATHSIG as u32);
        emit(JEQ, 1, 0, PR_SET_NO_NEW_PRIVS as u32);
        emit(RET, 0, 0, DENY);
        emit(RET, 0, 0, ALLOW);
    }
    // glibc uses prlimit64 for getrlimit. Require self and NULL new_limit
    // (check both halves of the 64-bit pointer).
    emit(JEQ, 0, 8, SYS_prlimit64 as u32);
    for (offset, skip) in [(ARG0, 5), (ARG2, 3), (ARG2 + 4, 1)] {
        emit(LD, 0, 0, offset);
        emit(JEQ, 0, skip, 0);
    }
    emit(RET, 0, 0, ALLOW);
    emit(RET, 0, 0, DENY);
    if stdin {
        // Even an accidentally inherited file descriptor must not supply input.
        // No path-based opens or metadata queries. Only anonymous mappings.
        for id in [SYS_read, SYS_readv, SYS_pread64, SYS_lseek, SYS_fstat] {
            emit(JEQ, 0, 4, id as u32);
            emit(LD, 0, 0, ARG0);
            emit(JEQ, 1, 0, 0);
            emit(RET, 0, 0, DENY);
            emit(RET, 0, 0, ALLOW);
        }
        emit(JEQ, 0, 4, SYS_mmap as u32);
        emit(LD, 0, 0, ARG3);
        emit(JSET, 1, 0, MAP_ANONYMOUS as u32);
        emit(RET, 0, 0, DENY);
        emit(RET, 0, 0, ALLOW);
    } else {
        for id in [
            SYS_capget,
            SYS_capset,
            SYS_mmap,
            SYS_read,
            SYS_readv,
            SYS_pread64,
            SYS_lseek,
            SYS_getcwd,
            SYS_getdents64,
            SYS_readlink,
            SYS_readlinkat,
            SYS_stat,
            SYS_lstat,
            SYS_fstat,
            SYS_newfstatat,
            SYS_statx,
            SYS_statfs,
            SYS_fstatfs,
            SYS_access,
            SYS_faccessat,
            SYS_faccessat2,
        ] {
            emit(JEQ, 0, 1, id as u32);
            emit(RET, 0, 0, ALLOW);
        }
    }
    for id in [
        // All backends need to enter the pinned or host-configured image.
        SYS_execve,
        SYS_close,
        SYS_brk,
        SYS_mprotect,
        SYS_munmap,
        SYS_mremap,
        SYS_madvise,
        SYS_arch_prctl,
        SYS_set_tid_address,
        SYS_set_robust_list,
        SYS_rseq,
        SYS_rt_sigaction,
        SYS_rt_sigprocmask,
        SYS_rt_sigreturn,
        SYS_sigaltstack,
        SYS_futex,
        SYS_sched_getaffinity,
        SYS_sched_yield,
        SYS_getcpu,
        SYS_getpid,
        SYS_getppid,
        SYS_gettid,
        SYS_getuid,
        SYS_geteuid,
        SYS_getgid,
        SYS_getegid,
        SYS_getgroups,
        SYS_getrandom,
        SYS_uname,
        SYS_clock_gettime,
        SYS_clock_getres,
        SYS_time,
        SYS_gettimeofday,
        SYS_nanosleep,
        SYS_clock_nanosleep,
        SYS_getrlimit,
        SYS_getrusage,
        SYS_poll,
        SYS_ppoll,
        SYS_restart_syscall,
        SYS_exit,
        SYS_exit_group,
    ] {
        emit(JEQ, 0, 1, id as u32);
        emit(RET, 0, 0, ALLOW);
    }
    emit(RET, 0, 0, DENY);
    bytes
}
