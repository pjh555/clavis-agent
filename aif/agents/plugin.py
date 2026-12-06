"""Hot-pluggable per-app agents (drop-in directories).

Each plugin is a directory containing `agent.json` and a Python module exposing
an `AppAgent` subclass.  The loader rescans directories on demand, so adding or
editing an agent does not require restarting the runtime.
"""
from __future__ import annotations

import importlib.util
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import AppAgent
from . import registry as _registry


@dataclass
class PluginSpec:
    key: str
    module: str
    class_name: str
    category: str = "other"
    verbs: tuple[str, ...] = ()
    tone: str = ""
    tools: tuple[str, ...] = ()


class AgentPluginLoader:
    def __init__(self, directories: list[str | Path]):
        self.directories = [Path(item).expanduser() for item in directories]
        self.loaded: dict[str, AppAgent] = {}
        self.errors: dict[str, str] = {}

    def _load_one(self, manifest: Path) -> AppAgent | None:
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            spec = PluginSpec(
                key=str(data.get("key") or manifest.parent.name),
                module=str(data.get("module") or "agent.py"),
                class_name=str(data.get("class") or "Agent"),
                category=str(data.get("category") or "other"),
                verbs=tuple(str(item) for item in data.get("verbs") or []),
                tone=str(data.get("tone") or ""),
                tools=tuple(str(item) for item in data.get("tools") or []))
            path = manifest.parent / spec.module
            if not path.is_file():
                raise FileNotFoundError(str(path))
            module_id = f"clavis_agent_plugin_{spec.key}"
            module_spec = importlib.util.spec_from_file_location(module_id, path)
            if module_spec is None or module_spec.loader is None:
                raise ImportError(path)
            module = importlib.util.module_from_spec(module_spec)
            module_spec.loader.exec_module(module)
            cls = getattr(module, spec.class_name)
            agent = cls()
            if not isinstance(agent, AppAgent):
                raise TypeError(f"{spec.class_name} is not an AppAgent")
            return agent
        except Exception as error:
            self.errors[str(manifest)] = str(error)
            return None

    def reload(self) -> dict[str, Any]:
        found: dict[str, AppAgent] = {}
        for directory in self.directories:
            if not directory.is_dir():
                continue
            for manifest in sorted(directory.glob("*/agent.json")):
                agent = self._load_one(manifest)
                if agent:
                    found[agent.key] = agent
        self.loaded = found
        _registry.set_external(found)
        return {"loaded": sorted(found), "errors": dict(self.errors)}
