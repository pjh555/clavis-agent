"""MCP server lifecycle and JSON-RPC transport.

Each terminal runtime owns one :class:`McpRuntime`; process handles, sessions,
tool maps and locks are instance state instead of daemon globals.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


class McpRuntime:
    def __init__(self, state_dir: str | Path, *, tool_error: Callable[[str], dict],
                 web_ua: str, ttl: float = 600.0, clock=time.time,
                 sandbox: Any | None = None):
        self.state_dir = Path(state_dir).expanduser()
        self.tool_error = tool_error
        self.web_ua = web_ua
        self.ttl = float(ttl)
        self.clock = clock
        self.sandbox = sandbox
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._closing = False
        self._refreshing: set[str] = set()
        self._invalidated: set[str] = set()
        self._states: dict[str, dict] = {}
        self._tools: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def config(self, config: dict) -> dict:
        value = config.get("mcp")
        return value if isinstance(value, dict) else {}

    def servers(self, config: dict) -> dict:
        value = self.config(config).get("servers")
        return value if isinstance(value, dict) else {}

    @staticmethod
    def sanitize_name(name: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:24]

    def full_name(self, server: str, tool_name: str) -> str:
        with self._lock:
            for full, (owner, name) in self._tools.items():
                if owner == server and name == tool_name:
                    return full
        return ""

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------
    @staticmethod
    def _queue_for(state: dict, message: dict) -> None:
        message_id = message.get("id")
        if message_id is None:
            return
        with state["responses"]:
            if message_id in state["inbox"]:
                state["inbox"][message_id] = message
                state["responses"].notify_all()

    def _reader(self, state: dict, proc) -> None:
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._queue_for(state, message)
        except Exception:
            pass
        finally:
            with state["responses"]:
                state["eof"] = True
                state["responses"].notify_all()

    def _spawn(self, name: str, cfg: dict) -> dict:
        command = str(cfg.get("command") or "").strip()
        if not command:
            raise RuntimeError("缺少启动命令")
        argv = shlex.split(command) + [str(item) for item in (cfg.get("args") or [])]
        env = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR",
                        "USER", "LOGNAME")
            if key in os.environ
        }
        local_bin = str(Path.home() / ".local/bin")
        if local_bin not in env.get("PATH", ""):
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        extra = cfg.get("env")
        if isinstance(extra, dict):
            env.update({str(key): str(value) for key, value in extra.items()})
        log_dir = self.state_dir / "mcp"
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
        launch_argv = list(argv)
        launch_env = dict(env)
        if self.sandbox is not None:
            try:
                wrapped = self.sandbox.wrap_mcp(
                    cfg, argv=argv, env=env, timeout=30.0)
            except Exception as error:
                raise RuntimeError(f"MCP 沙箱不可用：{error}") from error
            if list(wrapped) != list(argv):
                launch_argv = list(wrapped)
                launch_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        with (log_dir / (safe_name + ".stderr.log")).open("ab") as stderr_log:
            proc = subprocess.Popen(
                launch_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr_log, text=True, bufsize=1,
                cwd=str(Path.home()), env=launch_env, start_new_session=True)
        state = {"proc": proc, "url": "", "session": None, "next_id": 0,
                 "inbox": {}, "lock": threading.Lock(),
                 "responses": threading.Condition(), "eof": False}
        reader = threading.Thread(target=self._reader, args=(state, proc), daemon=True)
        try:
            reader.start()
        except BaseException:
            self._dispose(state)
            raise
        state["reader"] = reader
        return state

    def _http_request(self, state: dict, method: str, params=None, notify: bool = False,
                      timeout: int = 15):
        message: dict = {"jsonrpc": "2.0", "method": method}
        if notify:
            message_id = None
        else:
            state["next_id"] += 1
            message_id = state["next_id"]
            message["id"] = message_id
        if params is not None:
            message["params"] = params
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "User-Agent": self.web_ua}
        if state.get("session"):
            headers["Mcp-Session-Id"] = state["session"]
        request = urllib.request.Request(
            state["url"], method="POST",
            data=json.dumps(message).encode("utf-8"), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    state["session"] = session
                raw = response.read(4_000_000)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        if notify:
            return None
        candidates = []
        text = raw.decode("utf-8", "replace")
        try:
            candidates.append(json.loads(text))
        except ValueError:
            for match in re.findall(r"(?m)^data:\s*(.*)$", text):
                try:
                    candidates.append(json.loads(match))
                except ValueError:
                    continue
        for candidate in candidates:
            if isinstance(candidate, dict) and candidate.get("id") == message_id:
                if "error" in candidate:
                    raise RuntimeError(str(candidate["error"])[:300])
                return candidate.get("result") or {}
        raise RuntimeError("服务器没有返回有效响应")

    def _request(self, state: dict, method: str, params=None, timeout: int = 15,
                 notify: bool = False):
        if state.get("url"):
            with state["lock"]:
                return self._http_request(state, method, params, notify, timeout)
        message: dict = {"jsonrpc": "2.0", "method": method}
        waiter_key = None
        if params is not None:
            message["params"] = params
        try:
            with state["lock"]:
                if not notify:
                    state["next_id"] += 1
                    waiter_key = state["next_id"]
                    message["id"] = waiter_key
                    with state["responses"]:
                        state["inbox"][waiter_key] = None
                state["proc"].stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                state["proc"].stdin.flush()
            if notify:
                return None
            with state["responses"]:
                received = state["responses"].wait_for(
                    lambda: state["eof"] or state["inbox"][waiter_key] is not None,
                    timeout=timeout)
                response = state["inbox"][waiter_key]
            if not received:
                raise RuntimeError(f"响应超时（{timeout} 秒）")
            if response is None:
                raise RuntimeError("MCP 子进程已退出")
            if "error" in response:
                raise RuntimeError(str(response["error"])[:300])
            return response.get("result") or {}
        finally:
            if waiter_key is not None:
                with state["responses"]:
                    state["inbox"].pop(waiter_key, None)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def shutdown(self, name: str) -> None:
        with self._lock:
            if name in self._refreshing:
                self._invalidated.add(name)
            state = self._states.pop(name, None)
            for full_name in list(self._tools):
                if self._tools[full_name][0] == name:
                    del self._tools[full_name]
        self._dispose(state)

    @staticmethod
    def _dispose(state: dict | None) -> None:
        proc = (state or {}).get("proc")
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except OSError:
                pass
            reader = state.get("reader")
            if reader is not None:
                reader.join(timeout=0.5)
            streams = [proc.stdin]
            if reader is None or not reader.is_alive():
                streams.append(proc.stdout)
            for stream in streams:
                try:
                    stream.close()
                except Exception:
                    pass

    def shutdown_all(self) -> list[str]:
        with self._lock:
            names = list(self._states.keys() | self._refreshing)
        for name in names:
            self.shutdown(name)
        return names

    def close(self, timeout: float = 3.0) -> bool:
        """Composition-root lifecycle hook."""
        with self._idle:
            self._closing = True
            drained = self._idle.wait_for(lambda: not self._refreshing, timeout)
        self.shutdown_all()
        return drained

    def _initialize(self, name: str, cfg: dict) -> dict:
        url = str(cfg.get("url") or "").strip()
        state = ({"proc": None, "url": url, "session": None, "next_id": 0,
                  "inbox": {}, "lock": threading.Lock()}
                 if url else self._spawn(name, cfg))
        try:
            self._request(state, "initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "clavis-agent", "version": "1"}}, timeout=30)
            self._request(state, "notifications/initialized", notify=True)
            listing = self._request(state, "tools/list", {}, timeout=30)
            tools = [{"name": str(tool["name"]),
                      "description": str(tool.get("description") or ""),
                      "inputSchema": tool.get("inputSchema") or {"type": "object"}}
                     for tool in (listing.get("tools") or [])
                     if isinstance(tool, dict) and tool.get("name")]
            return {"state": state, "tools": tools}
        except BaseException:
            self._dispose(state)
            raise

    def refresh(self, name: str, config: dict) -> dict:
        cfg = self.servers(config).get(name)
        if not isinstance(cfg, dict) or cfg.get("enabled") is False:
            self.shutdown(name)
            return {"tools": [], "error": ""}
        with self._idle:
            if self._closing:
                return {"tools": [], "error": "MCP runtime is stopping"}
            if name in self._refreshing:
                return self._states.get(name) or {"tools": [], "error": "MCP refresh in progress"}
            self._refreshing.add(name)
        try:
            return self._refresh(name, cfg)
        finally:
            with self._idle:
                self._refreshing.remove(name)
                self._invalidated.discard(name)
                self._idle.notify_all()

    def _refresh(self, name: str, cfg: dict) -> dict:
        try:
            info = self._initialize(name, cfg)
        except Exception as error:
            print(f"[clavis-agent] mcp {name} refresh failed: {error}", flush=True)
            with self._lock:
                failed = {"tools": [], "error": str(error)[:300], "listed": self.clock()}
                if not self._closing and name not in self._invalidated:
                    if previous := self._states.get(name):
                        previous.update(error=failed["error"], listed=failed["listed"])
                    else:
                        self._states[name] = failed
                return failed
        state = info["state"]
        with self._lock:
            rejected = self._closing or name in self._invalidated
            if not rejected:
                previous = self._states.get(name)
                self._install(name, state, info["tools"])
        if rejected:
            self._dispose(state)
            return {"tools": [], "error": "MCP refresh cancelled"}
        self._dispose(previous)
        return state

    def _install(self, name: str, state: dict, tools: list[dict]) -> None:
        state.update({"tools": tools, "error": "", "listed": self.clock()})
        self._states[name] = state
        for full_name in [n for n, v in self._tools.items() if v[0] == name]:
            del self._tools[full_name]
        used = set(self._tools)
        for tool in tools:
            full = ("mcp__" + self.sanitize_name(name) + "__" + tool["name"])[:64]
            candidate = full
            index = 2
            while candidate in used:
                candidate = full[:60] + f"_{index}"
                index += 1
            used.add(candidate)
            self._tools[candidate] = (name, tool["name"])

    # ------------------------------------------------------------------
    # Public query / call API
    # ------------------------------------------------------------------
    def all_tools(self, config: dict, wait: float = 6.0) -> list[dict]:
        if self.config(config).get("enabled") is False:
            return []
        names = [name for name, cfg in self.servers(config).items()
                 if isinstance(cfg, dict) and cfg.get("enabled") is not False]
        todo = []
        with self._lock:
            if self._closing:
                return []
            for name in names:
                state = self._states.get(name)
                if name not in self._refreshing and (
                        state is None or self.clock() - state.get("listed", 0) > self.ttl
                        or state.get("error")):
                    todo.append(name)
        threads = []
        for name in todo:
            thread = threading.Thread(target=self.refresh,
                                      args=(name, config), daemon=True)
            thread.start()
            threads.append(thread)
        deadline = self.clock() + wait
        for thread in threads:
            thread.join(max(0.1, deadline - self.clock()))
        specs = []
        with self._lock:
            for full_name, (server, tool_name) in self._tools.items():
                state = self._states.get(server) or {}
                for tool in state.get("tools") or []:
                    if tool["name"] == tool_name:
                        specs.append({"type": "function", "function": {
                            "name": full_name,
                            "description": (f"[MCP:{server}] " + tool["description"])[:1200],
                            "parameters": tool.get("inputSchema") or {"type": "object"}}})
                        break
        return specs

    def call_tool(self, config: dict, full_name: str, arguments: dict) -> dict:
        with self._lock:
            if self._closing:
                return {**self.tool_error("MCP runtime is stopping"), "not_dispatched": True}
            target = self._tools.get(full_name)
        if not target:
            return {**self.tool_error("未知的 MCP 工具，请刷新"), "not_dispatched": True}
        server, tool_name = target
        state = self._states.get(server)
        if state is None or not state.get("tools"):
            state = self.refresh(server, config)
        if not state.get("tools"):
            return {**self.tool_error(
                f"MCP 服务器 {server} 不可用：{state.get('error') or '未知错误'}"),
                    "not_dispatched": True}
        try:
            result = self._request(state, "tools/call", {
                "name": tool_name, "arguments": arguments}, timeout=90)
        except Exception as error:
            self.refresh(server, config)
            return {**self.tool_error(f"MCP 调用失败：{error}"), "uncertain": True}
        pieces = []
        for item in (result.get("content") or []):
            if isinstance(item, dict):
                if item.get("type") == "text":
                    pieces.append(str(item.get("text") or ""))
                elif item.get("type") == "image":
                    pieces.append("[返回了图片内容]")
                else:
                    pieces.append("[非文本内容已省略]")
        if result.get("isError"):
            return self.tool_error("\n".join(pieces)[:2000] or "MCP 工具执行失败")
        return {"ok": True, "output": "\n".join(pieces)[:100_000] or "(无输出)"}

    def tools_payload(self) -> list[dict]:
        with self._lock:
            tools = []
            for full, value in self._tools.items():
                server, tool_name = value
                schema = {}
                for item in (self._states.get(server) or {}).get("tools") or []:
                    if item.get("name") == tool_name:
                        schema = item.get("inputSchema") or {}
                        break
                tools.append({"full": full, "server": server, "tool": tool_name,
                              "inputSchema": schema})
            return tools

    def status(self, config: dict) -> list[dict]:
        servers = []
        for name, cfg in self.servers(config).items():
            if not isinstance(cfg, dict):
                continue
            state = self._states.get(name)
            fresh = state is not None and self.clock() - state.get("listed", 0) <= self.ttl \
                and not state.get("error")
            if state is None or not fresh:
                state = self.refresh(name, config) or state
            entry = {"name": name, "enabled": cfg.get("enabled") is not False,
                     "command": str(cfg.get("command") or ""),
                     "url": str(cfg.get("url") or "")}
            live = self._states.get(name)
            if cfg.get("enabled") is False:
                entry["state"], entry["tools"] = "disabled", []
            else:
                entry["state"] = "ready" if live and not live.get("error") else "error"
                entry["error"] = (live or {}).get("error", "")
                entry["tools"] = [
                    {"name": tool["name"], "description": tool["description"][:120]}
                    for tool in (live or {}).get("tools") or []]
            entry["tool_count"] = len(entry.get("tools") or [])
            servers.append(entry)
        return servers

    def summary(self, config: dict) -> list[dict]:
        rows = []
        for name, cfg in self.servers(config).items():
            if not isinstance(cfg, dict):
                continue
            state = self._states.get(name) or {}
            enabled = cfg.get("enabled") is not False
            if not enabled:
                status = "disabled"
            elif state.get("error"):
                status = "error"
            elif state.get("tools"):
                status = "ready"
            else:
                status = "loading"
            rows.append({"name": name, "enabled": enabled,
                         "command": str(cfg.get("command") or ""),
                         "url": str(cfg.get("url") or ""),
                         "state": status,
                         "tool_count": len(state.get("tools") or [])})
        return rows
