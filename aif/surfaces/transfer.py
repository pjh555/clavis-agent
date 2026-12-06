"""L3 capability provider: device file transfer (互传).

Two backends share one job model:

* ``adb`` - wireless USB debugging, works today without extra services.  Push
  and pull are argv arrays (never a shell), the target stays inside
  ``transfer.remote_dir`` and filenames are sanitised.
* ``mishare`` - the Xiaomi share-channel receiver.  It is an external script
  because the Lyra/Express handshake is still reverse-engineered; the runtime
  only owns discovery, job state and the output directory.

Every transfer is a resumable, auditable job.  The shell polls jobs instead of
holding a long HTTP request open.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


def parse_adb_devices(output: str) -> list[dict]:
    """Parse ``adb devices -l`` output into structured devices."""
    devices: list[dict] = []
    for raw in str(output or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("List of devices", "* daemon", "adb server")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state not in ("device", "offline", "unauthorized", "bootloader", "recovery", "sideload"):
            continue
        attrs: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                attrs[key] = value
        devices.append({
            "id": serial,
            "serial": serial,
            "state": state,
            "available": state == "device",
            "model": attrs.get("model", "").replace("_", " "),
            "product": attrs.get("product", ""),
            "device": attrs.get("device", ""),
            "transport": attrs.get("transport_id", ""),
            "kind": "android",
        })
    return devices


def sanitize_name(name: str) -> str:
    value = Path(str(name or "")).name.strip()
    value = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "_", value)
    value = value.strip(". ")
    return value[:180] or f"transfer-{int(time.time())}"


def _human_bytes(value: int) -> str:
    size = float(max(0, int(value)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


@dataclass
class TransferJob:
    job_id: str
    direction: str
    status: str = "queued"
    backend: str = "adb"
    device: str = ""
    source: str = ""
    destination: str = ""
    bytes: int = 0
    bytes_label: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str = ""
    output: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class TransferManager:
    def __init__(self, *, config_provider: Callable[[], dict] | None = None,
                 state_dir: str | Path, runner: Callable[..., dict] | None = None,
                 synchronous: bool = False):
        self.config_provider = config_provider or (lambda: {})
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.history_path = self.state_dir / "transfers.json"
        self.runner = runner or self._run_process
        self.synchronous = synchronous
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._closed = False
        self._active: dict[str, TransferJob] = {}
        self._processes: dict[str, subprocess.Popen] = {}
        self.jobs: list[TransferJob] = self._load_jobs()
        interrupted = [job for job in self.jobs if job.status in ("queued", "running")]
        for job in interrupted:
            job.status = "interrupted"
            job.error = "Agent 已重启，传输结果需要核验"
            job.finished_at = time.time()
        if interrupted:
            self._save_jobs()

    # ------------------------------------------------------------------
    # Config / persistence
    # ------------------------------------------------------------------
    def _config(self) -> dict:
        try:
            config = self.config_provider() or {}
        except Exception:
            return {}
        cfg = config.get("transfer")
        return cfg if isinstance(cfg, dict) else {}

    def _adb(self) -> str:
        return str(self._config().get("adb") or shutil.which("adb") or "adb")

    def _timeout(self) -> int:
        try:
            return max(10, min(7200, int(self._config().get("timeout") or 1800)))
        except (TypeError, ValueError):
            return 1800

    def _max_bytes(self) -> int:
        try:
            return max(1024, int(self._config().get("max_bytes") or 2 * 1024 ** 3))
        except (TypeError, ValueError):
            return 2 * 1024 ** 3

    def _load_jobs(self) -> list[TransferJob]:
        try:
            payload = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        jobs: list[TransferJob] = []
        for item in (payload.get("jobs") if isinstance(payload, dict) else payload) or []:
            if not isinstance(item, dict) or not item.get("job_id"):
                continue
            fields = {name: item.get(name) for name in TransferJob.__dataclass_fields__
                      if name in item}
            try:
                jobs.append(TransferJob(**fields))
            except TypeError:
                continue
        return jobs[-68:]

    def _save_jobs(self) -> None:
        payload = {"version": 1, "jobs": [job.to_dict() for job in self.jobs]}
        temp = self.history_path.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(temp, 0o600)
            temp.replace(self.history_path)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    def list_devices(self) -> dict:
        cfg = self._config()
        adb_available = bool(shutil.which(self._adb()) or Path(self._adb()).is_file())
        adb_devices: list[dict] = []
        error = ""
        if adb_available:
            result = self.runner([self._adb(), "devices", "-l"], timeout=15, job_id="")
            if result.get("ok"):
                adb_devices = parse_adb_devices(result.get("output") or "")
            else:
                error = str(result.get("error") or "")
        script = str(cfg.get("mishare_script") or "")
        return {
            "ok": True,
            "devices": adb_devices,
            "backends": {
                "adb": {"available": adb_available, "devices": len(adb_devices),
                        "error": error},
                "mishare": {"available": bool(script and Path(script).is_file()),
                            "script": script, "phone_ip": str(cfg.get("phone_ip") or ""),
                            "port": int(cfg.get("port") or 7236)},
            },
            "config": {"remote_dir": str(cfg.get("remote_dir") or "/sdcard/Download/"),
                       "receive_dir": str(Path(str(cfg.get("receive_dir")
                                                   or "~/Downloads")).expanduser()),
                       "max_bytes": self._max_bytes()},
        }

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def _remote_dir(self, value: str = "") -> str:
        cfg = self._config()
        remote = str(value or cfg.get("remote_dir") or "/sdcard/Download/").strip()
        remote = remote.replace("..", "").replace("\x00", "")
        if not (remote.startswith("/sdcard/") or remote.startswith("/storage/emulated/0/")):
            remote = str(cfg.get("remote_dir") or "/sdcard/Download/").strip()
        if not remote.startswith("/"):
            remote = "/sdcard/Download/"
        if not remote.endswith("/"):
            remote += "/"
        return remote

    def send(self, path: str, *, device: str = "", remote_dir: str = "") -> dict:
        cfg = self._config()
        if cfg.get("enabled") is False:
            return {"ok": False, "error": "互传已在 Agent 设置中关闭"}
        local = Path(str(path or "")).expanduser()
        if not local.is_file():
            return {"ok": False, "error": "要发送的文件不存在"}
        try:
            size = local.stat().st_size
        except OSError as error:
            return {"ok": False, "error": str(error)}
        if size > self._max_bytes():
            return {"ok": False, "error": f"文件过大（{_human_bytes(size)}），上限 "
                                          f"{_human_bytes(self._max_bytes())}"}
        remote = self._remote_dir(remote_dir)
        target = remote + sanitize_name(local.name)
        job = TransferJob(job_id=uuid.uuid4().hex[:12], direction="push", backend="adb",
                          device=str(device or ""), source=str(local), destination=target,
                          bytes=size, bytes_label=_human_bytes(size))
        return self._start(job, self._push_command(job))

    def pull(self, remote_path: str, *, device: str = "", local_dir: str = "") -> dict:
        cfg = self._config()
        if cfg.get("enabled") is False:
            return {"ok": False, "error": "互传已在 Agent 设置中关闭"}
        remote = str(remote_path or "").strip()
        if not remote.startswith("/"):
            return {"ok": False, "error": "手机路径必须是绝对路径"}
        folder = Path(str(local_dir or cfg.get("receive_dir") or "~/Downloads")).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return {"ok": False, "error": f"无法创建接收目录：{error}"}
        destination = folder / sanitize_name(Path(remote).name)
        job = TransferJob(job_id=uuid.uuid4().hex[:12], direction="pull", backend="adb",
                          device=str(device or ""), source=remote,
                          destination=str(destination))
        return self._start(job, self._pull_command(job))

    def receive_mishare(self, *, phone_ip: str = "", port: int = 0) -> dict:
        cfg = self._config()
        if cfg.get("enabled") is False:
            return {"ok": False, "error": "互传已在 Agent 设置中关闭"}
        script = str(cfg.get("mishare_script") or "")
        if not script or not Path(script).is_file():
            return {"ok": False,
                    "error": "未配置 MiShare 接收脚本（transfer.mishare_script）"}
        output = Path(str(cfg.get("receive_dir") or "~/Downloads")).expanduser()
        try:
            output.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return {"ok": False, "error": f"无法创建接收目录：{error}"}
        args: Iterable[str] = cfg.get("mishare_args") or [
            "--phone-ip", "{phone_ip}", "--port", "{port}", "--wait",
        ]
        if isinstance(args, str):
            args = [args]
        ip = str(phone_ip or cfg.get("phone_ip") or "")
        values = {
            "phone_ip": ip,
            "port": str(int(port or cfg.get("port") or 7236)),
            "output": str(output),
            "script": script,
        }
        argv = [sys.executable, script] + [str(item).format(**values) for item in args]
        job = TransferJob(job_id=uuid.uuid4().hex[:12], direction="receive",
                          backend="mishare", device=ip or "share-panel",
                          source="MiShare", destination=str(output))
        return self._start(job, argv)

    def _push_command(self, job: TransferJob) -> list[str]:
        command = [self._adb()]
        if job.device:
            command += ["-s", job.device]
        return command + ["push", job.source, job.destination]

    def _pull_command(self, job: TransferJob) -> list[str]:
        command = [self._adb()]
        if job.device:
            command += ["-s", job.device]
        return command + ["pull", job.source, job.destination]

    def _start(self, job: TransferJob, command: list[str]) -> dict:
        with self._idle:
            if self._closed:
                return {"ok": False, "error": "文件互传正在关闭"}
            if len(self._active) >= 8:
                return {"ok": False, "error": "文件互传任务过多，请稍后重试"}
            self._active[job.job_id] = job
            self.jobs.append(job)
            recent = {item.job_id for item in self.jobs[-60:]}
            self.jobs = [item for item in self.jobs
                         if item.job_id in recent or item.job_id in self._active]
            self._save_jobs()
        if self.synchronous:
            self._run_job(job, command)
        else:
            thread = threading.Thread(target=self._run_job, args=(job, command),
                                      name=f"transfer-{job.job_id}", daemon=True)
            try:
                thread.start()
            except RuntimeError as error:
                with self._idle:
                    if job.status != "cancelled":
                        job.status, job.error = "failed", str(error)
                        job.finished_at = time.time()
                        self._save_jobs()
                    self._active.pop(job.job_id, None)
                    self._idle.notify_all()
                return {"ok": False, "error": str(error), "job": job.to_dict()}
        with self._lock:
            return {"ok": True, "job": job.to_dict(), "command": command[:6]}

    def _run_job(self, job: TransferJob, command: list[str]) -> None:
        try:
            self._execute(job, command)
        finally:
            with self._idle:
                self._active.pop(job.job_id, None)
                self._idle.notify_all()

    def _execute(self, job: TransferJob, command: list[str]) -> None:
        with self._lock:
            if job.status == "cancelled":
                return
            job.status = "running"
            job.started_at = time.time()
            self._save_jobs()
        try:
            result = self.runner(command, timeout=self._timeout(), job_id=job.job_id)
        except Exception as error:  # pragma: no cover - defensive
            result = {"ok": False, "error": str(error)}
        with self._lock:
            if job.status == "cancelled":
                job.finished_at = time.time()
                self._save_jobs()
                return
            job.status = "succeeded" if result.get("ok") else "failed"
            job.error = "" if result.get("ok") else str(result.get("error") or "传输失败")
            job.output = str(result.get("output") or "")[-4000:]
            job.finished_at = time.time()
            if job.direction in ("pull", "receive") and result.get("ok"):
                job.bytes = self._destination_size(job.destination)
                job.bytes_label = _human_bytes(job.bytes)
            self._save_jobs()

    @staticmethod
    def _destination_size(path: str) -> int:
        target = Path(path)
        if target.is_file():
            try:
                return target.stat().st_size
            except OSError:
                return 0
        total = 0
        for item in target.glob("**/*") if target.is_dir() else []:
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                pass
        return total

    def _run_process(self, command: list[str], *, timeout: int = 1800,
                     job_id: str = "") -> dict:
        with self._lock:
            job = self._active.get(job_id)
            if self._closed or (job is not None and job.status == "cancelled"):
                return {"ok": False, "error": "传输已取消"}
            try:
                process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
            except OSError as error:
                return {"ok": False, "error": f"无法启动传输命令：{error}"}
            if job_id:
                self._processes[job_id] = process
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            return {"ok": False, "error": f"传输超时（{timeout} 秒）"}
        finally:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            with self._lock:
                self._processes.pop(job_id, None)
        output = (stdout or "").strip()
        error = (stderr or "").strip()
        if process.returncode != 0:
            return {"ok": False, "error": (error or output or
                                           f"退出码 {process.returncode}")[:2000]}
        return {"ok": True, "output": (output + ("\n" + error if error else "")).strip()}

    # ------------------------------------------------------------------
    # Read API
    # ------------------------------------------------------------------
    def get(self, job_id: str) -> dict:
        with self._lock:
            job = next((item for item in self.jobs if item.job_id == job_id), None)
        return job.to_dict() if job else {}

    def list_jobs(self, *, limit: int = 20) -> list[dict]:
        with self._lock:
            return [job.to_dict() for job in reversed(self.jobs[-max(1, min(60, limit)):])]

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = next((item for item in self.jobs if item.job_id == job_id), None)
            if not job or job.status not in ("queued", "running"):
                return False
            job.status = "cancelled"
            job.finished_at = time.time()
            process = self._processes.get(job_id)
            if process is not None:
                try:
                    process.terminate()
                except OSError:
                    pass
            self._save_jobs()
            return True

    def close(self, timeout: float = 3.0) -> bool:
        with self._idle:
            self._closed = True
            for job_id in tuple(self._active):
                self.cancel(job_id)
            return self._idle.wait_for(lambda: not self._active, timeout)

    def wait(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + max(0.1, timeout)
        while time.time() < deadline:
            job = self.get(job_id)
            if job and job.get("status") not in ("queued", "running"):
                return job
            time.sleep(0.02)
        return self.get(job_id)
