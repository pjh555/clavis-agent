"""Bubblewrap execution sandbox for shell commands and MCP servers.

The daemon already has an approval layer, but approval is not containment.
This module adds a real process boundary around user/model supplied commands:

* all namespaces unshared (network only when explicitly requested);
* a cleared environment, so daemon secrets never reach the child;
* read-only system trees, a writable workspace, and a private /tmp;
* sensitive home directories masked with tmpfs/read-only bind mounts;
* a hard timeout that kills the whole bwrap process tree.

Platform helpers (Niri, ADB, audio, clipboard) deliberately stay on the host:
they need session sockets and devices that a sandbox must not expose.
"""
from __future__ import annotations

import os
import select
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

DEFAULT_MASK = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".netrc",
    ".git-credentials",
    ".bash_history",
    ".zsh_history",
    ".python_history",
    ".node_repl_history",
    ".password-store",
    ".local/share/keyrings",
    ".local/state/clavis-agent",
    ".config/clavis",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".config/Code",
    ".config/Code - OSS",
)

DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
_MAX_CAPTURE = 12_000


class SandboxError(RuntimeError):
    """The sandbox command could not be built or executed."""


class SandboxUnavailable(SandboxError):
    """No usable sandbox backend is configured."""


@dataclass(frozen=True)
class SandboxSpec:
    cwd: str
    profile: str = "workspace"
    read_only: tuple[str, ...] = ()
    read_write: tuple[str, ...] = ()
    mask: tuple[str, ...] = ()
    network: bool = False
    env: Mapping[str, str] = field(default_factory=dict)
    timeout: float = 60.0


@dataclass(frozen=True)
class ExecResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    timed_out: bool = False
    sandbox: str = ""
    error: str = ""

    @property
    def output(self) -> str:
        value = (self.stdout or "").rstrip()
        if self.stderr:
            value = (value + "\n" + self.stderr.rstrip()).strip()
        return value[:_MAX_CAPTURE]


class BwrapSandbox:
    """Build and run commands under bubblewrap."""

    name = "bwrap"

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("bwrap") or ""

    def available(self) -> bool:
        return bool(self.binary) and os.access(self.binary, os.X_OK)

    def build(self, spec: SandboxSpec, argv: Sequence[str]) -> list[str]:
        if not self.available():
            raise SandboxUnavailable("bwrap 不可用")
        if not argv:
            raise SandboxError("sandbox argv 不能为空")
        cwd = Path(str(spec.cwd or "")).expanduser()
        if not cwd.is_dir():
            raise SandboxError(f"工作目录不存在：{cwd}")
        cwd = cwd.resolve()
        argv = [str(item) for item in argv]

        command: list[str] = [
            self.binary,
            "--die-with-parent",
            "--new-session",
            "--unshare-all",
        ]
        if spec.network:
            command.append("--share-net")
        command.append("--cap-drop")
        command.append("ALL")
        command.extend(["--clearenv", "--ro-bind", "/usr", "/usr"])
        self._add_runtime_links(command)
        for path in ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf",
                     "/etc/hosts", "/etc/localtime", "/etc/ssl",
                     "/etc/ca-certificates"):
            if Path(path).exists():
                command.extend(["--ro-bind", path, path])
        if spec.network and Path("/etc/resolv.conf").exists():
            command.extend(["--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"])
        command.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])

        for path in spec.read_only:
            resolved = self._existing_path(path)
            if resolved is not None:
                command.extend(["--ro-bind", str(resolved), str(resolved)])
        for path in spec.read_write:
            resolved = self._existing_path(path)
            if resolved is not None:
                command.extend(["--bind", str(resolved), str(resolved)])

        command.extend(["--bind", str(cwd), str(cwd)])
        command.extend(["--chdir", str(cwd)])

        for path in spec.mask:
            resolved = self._existing_path(path)
            if resolved is None or resolved == cwd or self._inside(cwd, resolved):
                continue
            if resolved.is_dir():
                command.extend(["--tmpfs", str(resolved)])
            else:
                command.extend(["--ro-bind", "/dev/null", str(resolved)])

        env = self._environment(spec, cwd)
        for key, value in sorted(env.items()):
            command.extend(["--setenv", str(key), str(value)])
        command.append("--")
        command.extend(argv)
        return command

    def run(self, spec: SandboxSpec, argv: Sequence[str],
            *, input_text: str | None = None) -> ExecResult:
        command = self.build(spec, argv)
        try:
            completed = subprocess.run(
                command, input=input_text, text=True, capture_output=True,
                timeout=max(0.1, float(spec.timeout)), cwd=str(Path(spec.cwd)),
                env=self._launcher_env(),
            )
        except subprocess.TimeoutExpired as error:
            stdout = error.stdout or ""
            stderr = error.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            return ExecResult(False, stdout[: _MAX_CAPTURE],
                              stderr[: _MAX_CAPTURE], 124, True, self.name,
                              "沙箱命令超时")
        except OSError as error:
            return ExecResult(False, "", str(error), 127, False, self.name,
                              str(error))
        return ExecResult(
            ok=completed.returncode == 0,
            stdout=(completed.stdout or "")[: _MAX_CAPTURE],
            stderr=(completed.stderr or "")[: _MAX_CAPTURE],
            exit_code=int(completed.returncode),
            sandbox=self.name,
            error="" if completed.returncode == 0 else (
                (completed.stderr or completed.stdout or "")
                .strip()[: _MAX_CAPTURE] or f"退出码 {completed.returncode}"),
        )

    @staticmethod
    def _add_runtime_links(command: list[str]) -> None:
        for destination in ("/bin", "/lib", "/lib64", "/sbin"):
            path = Path(destination)
            if path.is_symlink():
                command.extend(["--symlink", os.readlink(path), destination])
            elif path.exists():
                command.extend(["--ro-bind", destination, destination])

    @staticmethod
    def _existing_path(value: str | Path) -> Path | None:
        path = Path(str(value)).expanduser()
        if not path.exists():
            return None
        return path.resolve()

    @staticmethod
    def _inside(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    @staticmethod
    def _environment(spec: SandboxSpec, cwd: Path) -> dict[str, str]:
        home = str(Path.home())
        bound_home = any(
            Path(str(path)).expanduser().resolve() == Path(home)
            for path in (*spec.read_write, *spec.read_only)
        )
        search_path = DEFAULT_PATH
        if bound_home:
            user_bins = [
                str(Path(home) / ".local/bin"),
                str(Path(home) / ".npm-global/bin"),
                str(Path(home) / ".cargo/bin"),
                str(Path(home) / ".bun/bin"),
            ]
            search_path = ":".join(user_bins + [DEFAULT_PATH])
        env = {
            "PATH": search_path,
            "HOME": home if bound_home else str(cwd),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": os.environ.get("TERM", "xterm-256color"),
            "TMPDIR": "/tmp",
            "USER": os.environ.get("USER", ""),
            "LOGNAME": os.environ.get("LOGNAME", ""),
        }
        env.update({str(key): str(value) for key, value in (spec.env or {}).items()})
        return env

    @staticmethod
    def _launcher_env() -> dict[str, str]:
        # bwrap itself needs almost nothing; keep the host environment out of
        # the launcher as well so a compromised bwrap wrapper cannot read it.
        return {"PATH": DEFAULT_PATH, "LANG": "C.UTF-8"}


class SandboxManager:
    """Config-driven selection of sandbox policy for shell and MCP."""

    def __init__(self, config_provider: Callable[[], Mapping[str, Any]] | None = None,
                 backend: Any | None = None):
        self.config_provider = config_provider or (lambda: {})
        self.backend = backend or BwrapSandbox()

    def config(self) -> dict[str, Any]:
        try:
            config = self.config_provider() or {}
        except Exception:
            return {}
        value = config.get("sandbox") if isinstance(config, dict) else None
        return value if isinstance(value, dict) else {}

    def mode(self) -> str:
        value = str(self.config().get("mode") or "auto").lower()
        return value if value in ("off", "auto", "strict") else "auto"

    def available(self) -> bool:
        return bool(getattr(self.backend, "available", lambda: False)())

    def status(self) -> dict:
        sandbox = self.config()
        return {
            "mode": self.mode(),
            "backend": str(getattr(self.backend, "name", "unknown")),
            "available": self.available(),
            "allow_unsandboxed": sandbox.get("allow_unsandboxed") is True,
            "network": sandbox.get("network") is True,
        }

    def require_backend(self) -> None:
        mode = self.mode()
        if mode == "off":
            return
        if self.available():
            return
        if mode == "auto" and self.config().get("allow_unsandboxed") is True:
            return
        raise SandboxUnavailable(
            "沙箱后端不可用；安装 bubblewrap 或显式设置 sandbox.allow_unsandboxed=true")

    def shell_spec(self, config: Mapping[str, Any], *, cwd: str,
                   timeout: float) -> SandboxSpec:
        sandbox = self.config()
        home = Path.home().resolve()
        target = Path(cwd).expanduser().resolve()
        read_write: list[str] = [str(target)]
        mask: list[str] = []
        if self._inside(target, home):
            read_write = [str(home)]
            mask = self._default_mask(home, target)
        for item in sandbox.get("workspace_roots") or []:
            path = Path(str(item)).expanduser()
            if path.exists():
                read_write.append(str(path.resolve()))
        for item in sandbox.get("mask") or []:
            path = Path(str(item)).expanduser()
            if not path.is_absolute():
                path = home / path
            if path.exists():
                mask.append(str(path.resolve()))
        return SandboxSpec(
            cwd=str(target),
            profile="workspace",
            read_write=tuple(dict.fromkeys(read_write)),
            mask=tuple(dict.fromkeys(mask)),
            network=bool(sandbox.get("network", False)),
            timeout=float(timeout),
        )

    def mcp_spec(self, cfg: Mapping[str, Any], *, argv: Sequence[str],
                 env: Mapping[str, str], timeout: float = 30.0) -> SandboxSpec:
        home = Path.home().resolve()
        cwd = Path(str(cfg.get("cwd") or home)).expanduser()
        if not cwd.is_dir():
            cwd = home
        cwd = cwd.resolve()
        read_only: list[str] = []
        for item in cfg.get("mounts") or []:
            path = Path(str(item)).expanduser()
            if path.exists():
                read_only.append(str(path.resolve()))
        for item in argv[:1]:
            path = Path(str(item)).expanduser()
            if path.exists():
                read_only.append(str(path.resolve().parent))
        for item in argv[1:]:
            path = Path(str(item)).expanduser()
            if path.is_absolute() and path.exists() and path.is_file():
                read_only.append(str(path.resolve().parent))
        sandbox = self.config()
        mask = self._default_mask(home, cwd)
        for item in sandbox.get("mask") or []:
            path = Path(str(item)).expanduser()
            if not path.is_absolute():
                path = home / path
            if path.exists():
                mask.append(str(path.resolve()))
        read_only.append(str(home))
        read_write = [str(cwd)]
        for item in cfg.get("writable") or []:
            path = Path(str(item)).expanduser()
            if path.exists():
                read_write.append(str(path.resolve()))
        return SandboxSpec(
            cwd=str(cwd),
            profile="mcp",
            read_only=tuple(dict.fromkeys(read_only)),
            read_write=tuple(dict.fromkeys(read_write)),
            mask=tuple(dict.fromkeys(mask)),
            network=bool(cfg.get("network", sandbox.get("network", False))),
            env=dict(env or {}),
            timeout=float(timeout),
        )

    def wrap_mcp(self, cfg: Mapping[str, Any], *, argv: Sequence[str],
                 env: Mapping[str, str], timeout: float = 30.0) -> list[str]:
        self.require_backend()
        if self.mode() == "off" or not self.available():
            return [str(item) for item in argv]
        spec = self.mcp_spec(cfg, argv=argv, env=env, timeout=timeout)
        return self.backend.build(spec, argv)

    def run_shell(self, command: str, config: Mapping[str, Any], *,
                  cwd: str, timeout: float,
                  input_text: str | None = None) -> ExecResult:
        self.require_backend()
        if self.mode() == "off" or not self.available():
            return self._run_host(command, cwd, timeout, input_text)
        spec = self.shell_spec(config, cwd=cwd, timeout=timeout)
        return self.backend.run(spec, ["/bin/sh", "-lc", str(command)],
                                input_text=input_text)

    def stream_shell(self, command: str, config: Mapping[str, Any], *,
                     cwd: str, timeout: float,
                     on_output: Callable[[str], None]) -> ExecResult:
        self.require_backend()
        if self.mode() == "off" or not self.available():
            argv = ["/bin/sh", "-lc", str(command)]
            return self._stream_process(argv, cwd=cwd, timeout=timeout,
                                        on_output=on_output, sandbox="host",
                                        env=None)
        spec = self.shell_spec(config, cwd=cwd, timeout=timeout)
        argv = self.backend.build(spec, ["/bin/sh", "-lc", str(command)])
        return self._stream_process(argv, cwd=cwd, timeout=timeout,
                                    on_output=on_output,
                                    sandbox=getattr(self.backend, "name", "sandbox"),
                                    env=self._launcher_env())

    @staticmethod
    def _stream_process(argv: Sequence[str], *, cwd: str, timeout: float,
                        on_output: Callable[[str], None], sandbox: str,
                        env: Mapping[str, str] | None) -> ExecResult:
        try:
            proc = subprocess.Popen(
                list(argv), cwd=cwd, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1,
                start_new_session=True, env=dict(env) if env is not None else None)
        except OSError as error:
            return ExecResult(False, error=str(error), sandbox=sandbox)
        chunks: list[str] = []
        timed_out = False
        deadline = time.monotonic() + max(0.1, float(timeout))
        assert proc.stdout is not None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            try:
                ready, _, _ = select.select([proc.stdout], [], [], min(0.2, remaining))
            except (OSError, ValueError):
                break
            if ready:
                line = proc.stdout.readline()
                if not line:
                    break
                text = line.rstrip("\n")
                chunks.append(text)
                try:
                    on_output(text)
                except Exception:
                    pass
            elif proc.poll() is not None:
                break
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=1)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        output = "\n".join(chunks)
        code = int(proc.returncode or 0)
        if timed_out:
            return ExecResult(False, output, "", 124, True, sandbox, "沙箱命令超时")
        return ExecResult(code == 0, output, "", code, False, sandbox,
                          "" if code == 0 else output[-2000:] or f"退出码 {code}")

    @staticmethod
    def _run_host(command: str, cwd: str, timeout: float,
                  input_text: str | None) -> ExecResult:
        try:
            completed = subprocess.run(
                str(command), shell=True, cwd=cwd, input=input_text,
                text=True, capture_output=True, timeout=max(0.1, float(timeout)))
        except subprocess.TimeoutExpired as error:
            return ExecResult(False, str(error), "", 124, True, "host",
                              "命令超时")
        except OSError as error:
            return ExecResult(False, "", str(error), 127, False, "host",
                              str(error))
        return ExecResult(
            ok=completed.returncode == 0,
            stdout=(completed.stdout or "")[: _MAX_CAPTURE],
            stderr=(completed.stderr or "")[: _MAX_CAPTURE],
            exit_code=int(completed.returncode),
            sandbox="host",
            error="" if completed.returncode == 0 else (
                (completed.stderr or completed.stdout or "").strip()[: _MAX_CAPTURE]
                or f"退出码 {completed.returncode}"),
        )

    @staticmethod
    def _inside(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    @staticmethod
    def _default_mask(home: Path, cwd: Path) -> list[str]:
        result = []
        for item in DEFAULT_MASK:
            path = (home / item).resolve()
            if not path.exists():
                continue
            if path == cwd or SandboxManager._inside(cwd, path):
                continue
            result.append(str(path))
        return result
