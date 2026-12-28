"""Wake-word and voice-session lifecycle.

The goal is to keep the microphone thread, stop event and shared state in one
explicit object instead of daemon module globals.  Speech recognition and TTS
implementations stay injected so the platform can swap engines.
"""
from __future__ import annotations

import array
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..platform_tools import tool_error
from .voice_emotion import classify as classify_emotion

VOICE_DIR_NAME = "voice"
VOSK_MODEL_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_VOSK_MODEL",
    str(Path.home() / ".local/share/clavis-agent/models/vosk-model-small-cn-0.22")))
ESPEAK_ROOT = Path(os.environ.get(
    "CLAVIS_AGENT_ESPEAK", str(Path.home() / ".local/clavis-voice/espeak-ng")))
VOSK_LIB_PATH = Path(os.environ.get(
    "CLAVIS_AGENT_VOSK_LIB",
    str(Path.home() / ".local/share/clavis-agent/vendor/vosk/libvosk.so")))
ASR_MAX_SECONDS = 120
ASR_MAX_BYTES = 8 * 1024 * 1024
TTS_MAX_CHARS = 9000
_VOSK_LIB = None
_VOSK_MODEL_CACHE = None


class VoiceRuntime:
    def __init__(self, *, state_dir: str | Path,
                 load_config: Callable[[], dict],
                 deepseek_ready: Callable[[dict], bool],
                 deepseek_provider: Callable[[dict], Any],
                 graphical_env: Callable[[], dict],
                 wake_event: Callable[[str], Any],
                 feedback: Any | None = None,
                 vosk_lib: Callable[[], Any] | None = None,
                 vosk_model: Callable[[], Any] | None = None):
        self.state_dir = Path(state_dir)
        self.voice_dir = self.state_dir / VOICE_DIR_NAME
        self.load_config = load_config
        self._deepseek_ready = deepseek_ready
        self._deepseek_provider = deepseek_provider
        self._graphical_env = graphical_env
        self._wake_event = wake_event
        self.feedback = feedback
        self._playback_process = None
        self._playback_lock = threading.RLock()
        self._vosk_lib_override = vosk_lib
        self._vosk_model_override = vosk_model
        self.voice_lock = threading.RLock()
        self.wake_lock = threading.Lock()
        self.voice_state: dict[str, Any] = {
            "active": False,
            "partial": "",
            "text": "",
            "error": "",
            "started": 0.0,
            "seconds": 0.0,
            "stop": False,
        }
        self.wake_state: dict[str, Any] = {
            "active": False,
            "detected": False,
            "text": "",
            "error": "",
            "phrase": "",
            "count": 0,
        }
        self._wake_thread: threading.Thread | None = None
        self._wake_stop = threading.Event()

    # ------------------------------------------------------------------
    # Wake word
    # ------------------------------------------------------------------
    @staticmethod
    def normalize(value: str) -> str:
        return re.sub(r"[\s\-_，。,.!?！？]+", "", str(value or "").lower())

    def matches(self, text: str, phrase: str) -> bool:
        heard = self.normalize(text)
        wanted = self.normalize(phrase)
        if not heard or not wanted:
            return False
        if wanted in heard:
            return True
        if "clavis" in wanted or "clavis" in heard:
            return any(token in heard for token in
                       ("clavis", "克拉维斯", "克劳维斯", "克拉维"))
        if wanted == "你好":
            return heard.startswith("你好") and len(heard) <= 12
        return False

    def _wake_loop(self, phrase: str) -> None:
        lib = self._vosk_lib()
        model = self._vosk_model()
        if lib is None or model is None:
            with self.wake_lock:
                self.wake_state.update({"active": False,
                                        "error": "本地 Vosk 模型不可用"})
            return
        recognizer = lib.vosk_recognizer_new(model, 16000.0)
        if not recognizer:
            with self.wake_lock:
                self.wake_state.update({"active": False,
                                        "error": "无法创建唤醒词识别器"})
            return
        command = ["parecord", "--raw", "--format=s16le", "--rate=16000",
                   "--channels=1", "--file-format=raw"]
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=self._graphical_env())
        except Exception as error:
            with self.wake_lock:
                self.wake_state.update({
                    "active": False, "error": f"无法打开麦克风：{error}"})
            try:
                lib.vosk_recognizer_free(recognizer)
            except Exception:
                pass
            return
        with self.wake_lock:
            self.wake_state.update({"active": True, "detected": False,
                                    "error": "", "phrase": phrase})
        try:
            while not self._wake_stop.is_set():
                chunk = process.stdout.read(1600)
                if not chunk:
                    break
                if lib.vosk_recognizer_accept_waveform(
                        recognizer, chunk, len(chunk)):
                    raw = lib.vosk_recognizer_result(recognizer)
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    text = str(data.get("text") or "").strip()
                else:
                    raw = lib.vosk_recognizer_partial_result(recognizer)
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    text = str(data.get("partial") or data.get("text") or "").strip()
                if text and self.matches(text, phrase):
                    with self.wake_lock:
                        self.wake_state.update({
                            "detected": True, "text": text,
                            "count": int(self.wake_state.get("count") or 0) + 1})
                    try:
                        self._wake_event(text)
                    except Exception:
                        pass
                    break
        except Exception as error:
            with self.wake_lock:
                self.wake_state["error"] = str(error)[:300]
        finally:
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                pass
            try:
                lib.vosk_recognizer_free(recognizer)
            except Exception:
                pass
            with self.wake_lock:
                self.wake_state["active"] = False

    def wake_start(self, config: dict) -> dict:
        voice_cfg = self.voice_config(config)
        phrase = str(voice_cfg.get("wake_word") or "你好 Clavis").strip()
        with self.wake_lock:
            if self.wake_state.get("active"):
                return {"ok": True, "already": True,
                        "state": dict(self.wake_state)}
            self._wake_stop = threading.Event()
            self.wake_state.update({
                "active": True, "detected": False, "text": "",
                "error": "", "phrase": phrase})
            self._wake_thread = threading.Thread(
                target=self._wake_loop, args=(phrase,),
                name="clavis-wake", daemon=True)
            self._wake_thread.start()
        return {"ok": True, "state": dict(self.wake_state)}

    def wake_stop(self) -> dict:
        self._wake_stop.set()
        with self.wake_lock:
            self.wake_state["active"] = False
            return {"ok": True, "state": dict(self.wake_state)}

    def wake_ack(self) -> dict:
        with self.wake_lock:
            self.wake_state["detected"] = False
            self.wake_state["text"] = ""
            return {"ok": True, "state": dict(self.wake_state)}

    # ------------------------------------------------------------------
    # Voice session
    # ------------------------------------------------------------------
    def stop_voice(self) -> dict:
        self.voice_state["stop"] = True
        return {"ok": True}

    def voice_config(self, config: dict) -> dict:
        value = config.get("voice")
        return value if isinstance(value, dict) else {}

    def _vosk_lib(self, ):
        if self._vosk_lib_override is not None:
            return self._vosk_lib_override()
        global _VOSK_LIB
        if _VOSK_LIB is not None:
            return _VOSK_LIB
        if not VOSK_LIB_PATH.exists():
            return None
        try:
            lib = ctypes.CDLL(str(VOSK_LIB_PATH))
        except OSError:
            return None
        lib.vosk_set_log_level.argtypes = [ctypes.c_int]
        lib.vosk_model_new.argtypes = [ctypes.c_char_p]
        lib.vosk_model_new.restype = ctypes.c_void_p
        lib.vosk_model_free.argtypes = [ctypes.c_void_p]
        lib.vosk_recognizer_new.argtypes = [ctypes.c_void_p, ctypes.c_float]
        lib.vosk_recognizer_new.restype = ctypes.c_void_p
        lib.vosk_recognizer_free.argtypes = [ctypes.c_void_p]
        lib.vosk_recognizer_accept_waveform.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.vosk_recognizer_accept_waveform.restype = ctypes.c_int
        lib.vosk_recognizer_result.argtypes = [ctypes.c_void_p]
        lib.vosk_recognizer_result.restype = ctypes.c_char_p
        lib.vosk_recognizer_partial_result.argtypes = [ctypes.c_void_p]
        lib.vosk_recognizer_partial_result.restype = ctypes.c_char_p
        lib.vosk_recognizer_final_result.argtypes = [ctypes.c_void_p]
        lib.vosk_recognizer_final_result.restype = ctypes.c_char_p
        _VOSK_LIB = lib
        return lib

    def _vosk_model(self, ):
        if self._vosk_model_override is not None:
            return self._vosk_model_override()
        global _VOSK_MODEL_CACHE
        lib = self._vosk_lib()
        if lib is None or not VOSK_MODEL_DIR.exists():
            return None
        if _VOSK_MODEL_CACHE is None:
            try:
                lib.vosk_set_log_level(-1)
                handle = lib.vosk_model_new(str(VOSK_MODEL_DIR).encode("utf-8"))
            except Exception:
                return None
            if not handle:
                return None
            _VOSK_MODEL_CACHE = handle
        return _VOSK_MODEL_CACHE

    @staticmethod
    def _espeak_binary() -> str:
        binary = ESPEAK_ROOT / "usr/bin/espeak-ng"
        return str(binary) if binary.exists() else (shutil.which("espeak-ng") or "")

    def _espeak_env(self, ) -> dict | None:
        binary = ESPEAK_ROOT / "usr/bin/espeak-ng"
        if not binary.exists():
            return None
        env = os.environ.copy()
        libdir = ESPEAK_ROOT / "usr/lib/aarch64-linux-gnu"
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = str(libdir) + (":" + existing if existing else "")
        env["ESPEAK_DATA_PATH"] = str(libdir)
        return env

    def _speech_engine(self, config: dict, kind: str) -> str:
        """Resolve the engine used for "stt" or "tts".

        Returns "deepseek", "local" or "" when nothing is usable. "auto" prefers
        the DeepSeek application APIs and falls back to the on-device engines.
        """
        voice_cfg = self.voice_config(config)
        key = "stt_engine" if kind == "stt" else "tts_engine"
        preferred = str(voice_cfg.get(key) or "auto").strip().lower()
        cloud = self._deepseek_ready(config)
        if kind == "stt":
            local = self._vosk_model() is not None
            local_name = "vosk"
        else:
            local = bool(self._espeak_binary())
            local_name = "espeak"
        if preferred == "deepseek":
            return "deepseek" if cloud else ""
        if preferred == local_name:
            return "local" if local else ""
        if preferred not in ("auto", ""):
            return ""
        if cloud:
            return "deepseek"
        return "local" if local else ""

    def voice_capabilities(self, ) -> dict:
        config = self.load_config()
        stt = self._speech_engine(config, "stt")
        tts = self._speech_engine(config, "tts")
        return {
            "stt": bool(stt),
            "tts": bool(tts),
            "stt_engine": stt,
            "tts_engine": tts,
            "deepseek": self._deepseek_ready(config),
            "model_present": VOSK_MODEL_DIR.exists(),
            "model_dir": str(VOSK_MODEL_DIR),
            "streaming_asr": "partial" if VOSK_MODEL_DIR.exists() else False,
            "streaming_tts": "sentence-chunked",
            "barge_in": True,
            "speaker_id": False,
            "emotion": "text-heuristic",
        }

    def _tts_clean(self, text: str) -> str:
        text = re.sub(r"```.*?```", " 代码省略 ", text or "", flags=re.S)
        text = re.sub(r"`([^`]*)`", r"\1", text)
        text = re.sub(r"\*\*?|__?|#{1,6} ", " ", text)
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:600]

    def _tts_render(self, config: dict, text: str, voice_cfg: dict, engine: str, output: Path) -> None:
        """Render `text` to `output` with one engine; raises on failure."""
        if engine == "deepseek":
            voice_id = str(voice_cfg.get("tts_voice_id") or "stella").strip().lower()
            if voice_id not in ("stella", "tide"):
                voice_id = "stella"
            produced = Path(self._deepseek_tts(config, text, voice_id))
            if produced != output:
                output.write_bytes(produced.read_bytes())
                try:
                    produced.unlink()
                except OSError:
                    pass
            return
        command = [
            self._espeak_binary(),
            "-v", str(voice_cfg.get("tts_voice") or "zh-cn"),
            "-s", str(int(voice_cfg.get("tts_speed") or 150)),
            "-a", "185", "-g", "4",
            "-w", str(output), "--", text,
        ]
        proc = subprocess.run(command, capture_output=True, timeout=30, env=self._espeak_env())
        if proc.returncode != 0 or not output.exists() or output.stat().st_size == 0:
            message = proc.stderr.decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(message or "语音合成失败")

    def tts_speak(self, config: dict, text: str) -> dict:
        if self.voice_config(config).get("enabled") is False:
            return tool_error("语音功能未启用")
        text = self._tts_clean(text)
        if not text:
            return tool_error("没有可朗读的文本")
        voice_cfg = self.voice_config(config)
        engine = self._speech_engine(config, "tts")
        if not engine:
            return tool_error("没有可用的语音合成引擎")
        # "auto" promises a working result: if the cloud call fails at runtime
        # (balance, network, quota) the on-device voice takes over.
        candidates = [engine]
        if engine == "deepseek" and str(voice_cfg.get("tts_engine") or "auto") == "auto" \
                and self._espeak_binary():
            candidates.append("local")
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        output = self.voice_dir / f"tts-{uuid.uuid4().hex[:12]}.wav"
        last_error = ""
        for candidate in candidates:
            try:
                self._tts_render(config, text, voice_cfg, candidate, output)
            except Exception as error:
                last_error = str(error)
                continue
            os.chmod(output, 0o600)
            # keep only the newest few clips
            clips = sorted(self.voice_dir.glob("tts-*.wav"), key=lambda item: item.stat().st_mtime)
            for stale in clips[:-6]:
                try:
                    stale.unlink()
                except OSError:
                    pass
            result = {"ok": True, "output": {
                "path": str(output), "engine": candidate,
                "emotion": classify_emotion(text)}}
            if candidate != engine:
                result["output"]["fallback_from"] = engine
                result["output"]["fallback_reason"] = last_error[:200]
            return result
        return tool_error(f"语音合成失败：{last_error}" if last_error else "语音合成失败")

    def _audio_player(self) -> str:
        for name in ("pw-play", "paplay", "aplay"):
            path = shutil.which(name)
            if path:
                return path
        return ""

    def _monitor_source(self) -> str:
        for command in (["pactl", "get-default-sink"],):
            try:
                result = subprocess.run(command, capture_output=True,
                                        text=True, timeout=3)
            except Exception:
                continue
            sink = (result.stdout or "").strip()
            if result.returncode == 0 and sink:
                return sink + ".monitor"
        try:
            result = subprocess.run(["pactl", "list", "short", "sources"],
                                    capture_output=True, text=True, timeout=3)
            for line in (result.stdout or "").splitlines():
                fields = line.split()
                if len(fields) > 1 and fields[1].endswith(".monitor"):
                    return fields[1]
        except Exception:
            pass
        return ""

    def play(self, path: str | Path, *, verify: bool = False,
             timeout: float = 30.0) -> dict:
        """Play a synthesized clip and optionally measure the real output.

        The measurement records the default sink monitor while the clip plays,
        so ``audible`` is based on captured PCM, not on the file existing.
        """
        target = Path(path).expanduser().resolve()
        try:
            target.relative_to(self.voice_dir.resolve())
        except ValueError:
            return tool_error("只能播放本地合成的语音文件")
        if not target.exists() or target.stat().st_size == 0:
            return tool_error("语音文件不存在")
        player = self._audio_player()
        if not player:
            return tool_error("没有可用的音频播放器")
        monitor = self._monitor_source() if verify else ""
        if not verify or not monitor:
            try:
                played = self._run_player(player, target, timeout)
            except Exception as error:
                return tool_error(f"语音播放失败：{error}")
            if played.returncode != 0:
                return tool_error((played.stderr or "语音播放失败".encode()).decode(
                    "utf-8", "replace")[:200])
            return {"ok": True, "path": str(target), "player": player,
                    "audible": None, "verify_error": "没有可用的录音监视源"
                    if verify else ""}
        raw = self.voice_dir / f"playback-{uuid.uuid4().hex[:10]}.raw"
        handle = open(raw, "wb")
        recorder = None
        try:
            recorder = subprocess.Popen(
                ["parec", "--device=" + monitor, "--rate=24000",
                 "--channels=1", "--format=s16le", "--file-format=raw"],
                stdout=handle, stderr=subprocess.DEVNULL)
            time.sleep(0.35)
            played = self._run_player(player, target, timeout)
            time.sleep(0.25)
            if played.returncode != 0:
                return tool_error((played.stderr or "语音播放失败".encode()).decode(
                    "utf-8", "replace")[:200])
        except Exception as error:
            return tool_error(f"语音播放失败：{error}")
        finally:
            if recorder is not None and recorder.poll() is None:
                recorder.terminate()
                try:
                    recorder.wait(timeout=3)
                except Exception:
                    recorder.kill()
            handle.close()
        samples = array.array("h")
        try:
            data = raw.read_bytes()
            samples.frombytes(data[:len(data) // 2 * 2])
        finally:
            try:
                raw.unlink()
            except OSError:
                pass
        peak = max((abs(value) for value in samples), default=0)
        rms = self._rms(samples)
        return {"ok": True, "path": str(target), "player": player,
                "sink": monitor, "samples": len(samples),
                "peak": peak, "rms": rms,
                "audible": peak >= 500 and rms >= 40}

    def _run_player(self, player: str, target: Path, timeout: float):
        process = subprocess.Popen([player, str(target)],
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        with self._playback_lock:
            self._playback_process = process
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        finally:
            with self._playback_lock:
                if self._playback_process is process:
                    self._playback_process = None
        return type("Playback", (), {
            "returncode": process.returncode,
            "stdout": stdout, "stderr": stderr})()

    def stop_playback(self) -> dict:
        with self._playback_lock:
            process = self._playback_process
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except Exception:
                    process.kill()
                return {"ok": True, "stopped": True}
        return {"ok": True, "stopped": False}

    def speak_and_play(self, config: dict, text: str, *,
                       verify: bool = False) -> dict:
        result = self.tts_speak(config, text)
        if not result.get("ok"):
            return result
        output = result.setdefault("output", {})
        playback = self.play(str(output.get("path") or ""), verify=verify)
        playback["playback_id"] = "pb_" + uuid.uuid4().hex[:16]
        output["playback"] = playback
        if self.feedback is not None and playback.get("ok"):
            try:
                self.feedback.record(playback["playback_id"],
                                     str(output.get("path") or ""), playback)
            except Exception:
                pass
        if not playback.get("ok"):
            return {**result, "ok": False, "error": playback.get("error")}
        return result

    def confirm_playback(self, playback_id: str, audible: bool,
                         notes: str = "") -> dict:
        if self.feedback is None:
            return tool_error("语音反馈存储不可用")
        return self.feedback.confirm(playback_id, audible, notes)

    def playback_state(self, limit: int = 10) -> dict:
        if self.feedback is None:
            return {"ok": True, "playbacks": []}
        return self.feedback.latest(limit)

    def _rms(self, samples: array.array) -> int:
        if not samples:
            return 0
        total = 0
        for value in samples:
            total += value * value
        return int((total / len(samples)) ** 0.5)

    def listen(self, config: dict) -> dict:
        voice_cfg = self.voice_config(config)
        if voice_cfg.get("enabled") is False:
            return tool_error("语音输入未启用")
        engine = self._speech_engine(config, "stt")
        if not engine:
            return tool_error("没有可用的语音识别引擎")
        # The on-device model is optional when the cloud engine is used: it only
        # provides live partial results while the user is still speaking.
        recognizer = None
        if self._vosk_model() is not None:
            lib = self._vosk_lib()
            recognizer = lib.vosk_recognizer_new(self._vosk_model(), 16000.0)
            if not recognizer:
                recognizer = None
        with self.voice_lock:
            if self.voice_state["active"]:
                return tool_error("语音会话正在进行中")
            self.voice_state.update({
                "active": True, "partial": "", "text": "", "error": "",
                "stop": False, "started": time.time(), "seconds": 0.0,
            })
        try:
            result, pcm, local_text = self._voice_capture(config, voice_cfg, engine, recognizer)
        finally:
            self.voice_state["active"] = False
            self.voice_state["stop"] = False
        if not result.get("ok") or engine != "deepseek":
            return result
        if not pcm:
            return tool_error("没有采集到音频")
        if len(pcm) > ASR_MAX_BYTES:
            return tool_error("录音超过 DeepSeek 语音识别的大小上限（8MB）")
        try:
            text = self._deepseek_asr(config, self._pcm_to_wav(pcm))
        except Exception as error:
            # "auto" falls back to the on-device transcript the recognizer already
            # produced while the user was speaking.
            if str(voice_cfg.get("stt_engine") or "auto") == "auto" and local_text:
                self.voice_state["text"] = local_text
                result["output"]["text"] = local_text
                result["output"]["engine"] = "local"
                result["output"]["fallback_from"] = "deepseek"
                result["output"]["fallback_reason"] = str(error)[:200]
                return result
            return tool_error(f"语音识别失败：{error}")
        self.voice_state["text"] = text
        result["output"]["text"] = text
        result["output"]["engine"] = "deepseek"
        return result

    def _voice_capture(self, config: dict, voice_cfg: dict, engine: str,
                       recognizer) -> tuple[dict, bytes, str]:
        lib = self._vosk_lib() if recognizer is not None else None
        source = str(voice_cfg.get("source") or "")
        command = ["parecord", "--raw", "--format=s16le", "--rate=16000",
                   "--channels=1", "--file-format=raw"]
        if source:
            command += ["--device", source]
        try:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception as error:
            return tool_error(f"无法打开麦克风：{error}"), b"", ""

        chunk_bytes = 3200  # 100 ms of 16 kHz mono s16le
        threshold = max(150, int(voice_cfg.get("vad_threshold") or 500))
        silence_limit = max(250, int(voice_cfg.get("vad_silence_ms") or 450))
        max_seconds = max(5, min(ASR_MAX_SECONDS,
                                  int(voice_cfg.get("max_seconds") or 20)))
        noise = []
        level = threshold
        speech_started = False
        speech_ms = 0
        silence_ms = 0
        result_text = ""
        pcm = bytearray()
        started = self.voice_state["started"]
        try:
            while True:
                if self.voice_state["stop"]:
                    break
                chunk = proc.stdout.read(chunk_bytes)
                if not chunk:
                    break
                pcm += chunk
                samples = array.array("h")
                samples.frombytes(chunk)
                rms = self._rms(samples)
                elapsed = time.time() - started
                if not speech_started:
                    if len(noise) < 15:
                        noise.append(rms)
                        level = max(threshold, sum(noise) / len(noise) * 3.0 + 120)
                    if rms > level:
                        speech_started = True
                    elif elapsed > 8.0:
                        self.voice_state["error"] = "没有检测到说话"
                        break
                else:
                    speech_ms += 100
                    if rms > level * 0.55:
                        silence_ms = 0
                    else:
                        silence_ms += 100
                        if silence_ms >= silence_limit and speech_ms >= 400:
                            break
                    if elapsed >= max_seconds:
                        break
                if recognizer is not None:
                    if lib.vosk_recognizer_accept_waveform(recognizer, chunk, len(chunk)):
                        raw = lib.vosk_recognizer_result(recognizer)
                        data = json.loads(raw.decode("utf-8")) if raw else {}
                        result_text = (data.get("text") or result_text).strip() or result_text
                    else:
                        raw = lib.vosk_recognizer_partial_result(recognizer)
                        data = json.loads(raw.decode("utf-8")) if raw else {}
                        partial = str(data.get("partial") or data.get("text") or "")
                        if partial:
                            self.voice_state["partial"] = partial
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                pass
            final = ""
            if recognizer is not None:
                raw = lib.vosk_recognizer_final_result(recognizer)
                final = json.loads(raw.decode("utf-8")).get("text", "") if raw else ""
                try:
                    lib.vosk_recognizer_free(recognizer)
                except Exception:
                    pass
            text = (result_text or str(final)).strip()
            if engine == "local":
                self.voice_state["text"] = text
            self.voice_state["seconds"] = round(time.time() - started, 2)
            local_text = text
        return {
            "ok": True,
            "output": {
                "text": self.voice_state["text"],
                "partial": self.voice_state["partial"],
                "seconds": self.voice_state["seconds"],
                "error": self.voice_state["error"],
                "stopped": bool(self.voice_state["stop"]),
            },
        }, bytes(pcm), local_text

    def _pcm_to_wav(self, pcm: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
        """Wrap raw 16-bit little-endian PCM in a RIFF/WAVE container."""
        bits = 16
        block_align = channels * bits // 8
        byte_rate = sample_rate * block_align
        header = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
                  + struct.pack("<IHHIIHH", 16, 1, channels, sample_rate,
                                byte_rate, block_align, bits)
                  + b"data" + struct.pack("<I", len(pcm)))
        return header + pcm

    def _deepseek_asr(self, config: dict, wav_data: bytes) -> str:
        """Speech to text through the DeepSeek ASR API."""
        provider = self._deepseek_provider(config)
        if provider is None:
            raise RuntimeError("DeepSeek 语音识别不可用")
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        path = self.voice_dir / f"asr-{uuid.uuid4().hex[:12]}.wav"
        try:
            path.write_bytes(wav_data)
            result = provider.asr(str(path))
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        return str(result.get("text") or "").strip()

    def _deepseek_tts(self, config: dict, text: str, voice_id: str) -> str:
        """Text to speech through the DeepSeek TTS API; returns the WAV path."""
        provider = self._deepseek_provider(config)
        if provider is None:
            raise RuntimeError("DeepSeek 语音合成不可用")
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        output = self.voice_dir / f"tts-{uuid.uuid4().hex[:12]}.wav"
        result = provider.tts(text[:TTS_MAX_CHARS], voice_id=voice_id, out_path=str(output))
        return str((result.get("output") or {}).get("path") or output)

    def close(self) -> None:
        self.stop_and_wait()

    def stop_and_wait(self, timeout: float = 3.0) -> bool:
        self.stop_voice()
        self.wake_stop()
        with self.wake_lock:
            worker = self._wake_thread
        if worker is not None:
            worker.join(timeout=timeout)
        return worker is None or not worker.is_alive()
