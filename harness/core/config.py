"""配置：复用 v1 的 LLM Key（只读），v2 自身设置独立落盘。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from core import util

ROOT = Path(__file__).resolve().parent.parent          # harness/
PROJECT_ROOT = ROOT.parent                            # brigade/
WORKSPACE = PROJECT_ROOT / "workspace"                 # 复用 v1 资产，禁止写 config.yaml
V1_CONFIG = WORKSPACE / "config.yaml"
SETTINGS = ROOT / "workspace" / "settings.json"
RUNTIME_DIR = ROOT / ".runtime"

DEFAULTS: dict[str, Any] = {
    "llm": {
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "temperature": 0.3,
        "max_tokens": 4096,
    },
    "server": {"host": "127.0.0.1", "port": 3080},
    "execution": {
        "mode": "auto",
        "max_steps": 25,
        "max_rounds": 12,
        "max_concurrency": 3,
        "budget_usd": 0.0,
        "approval": "sensitive",
    },
    "paths": {
        "skills": "skills",
        "playbooks": "playbooks",
        "agents": "agents",
        "commands": "commands",
        "hooks": "hooks",
        "mcp": "mcp",
        "plugins": "plugins",
        "brain": "brain",
        "projects": "projects",
    },
    "ui": {"theme": "light"},
}


def _v1_llm() -> dict[str, Any]:
    """只读 v1 的 llm 段，复用用户已经配置好的 DeepSeek API Key。"""
    if not V1_CONFIG.exists():
        return {}
    try:
        data = yaml.safe_load(V1_CONFIG.read_text(encoding="utf-8")) or {}
        llm = data.get("llm") or {}
        return llm if isinstance(llm, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def load() -> dict[str, Any]:
    settings = util.read_json(SETTINGS, {}) or {}
    if not isinstance(settings, dict):
        settings = {}
    cfg = util.deep_merge(DEFAULTS, settings)
    # llm：默认值 <- v1 config.yaml <- v2 settings.json（后者可覆盖）
    llm = util.deep_merge(util.deep_merge(DEFAULTS["llm"], _v1_llm()), settings.get("llm") or {})
    cfg["llm"] = llm
    env_key = os.environ.get("BRIGADE_API_KEY")
    if env_key:
        cfg["llm"]["api_key"] = env_key
    return cfg


def save(patch: dict[str, Any]) -> dict[str, Any]:
    """只写 harness/workspace/settings.json，绝不写 v1 的 config.yaml。"""
    settings = util.read_json(SETTINGS, {}) or {}
    if not isinstance(settings, dict):
        settings = {}
    merged = util.deep_merge(settings, patch or {})
    util.atomic_write_json(SETTINGS, merged)
    return load()


def workspace_path(key: str) -> Path:
    cfg = load()
    rel = cfg["paths"].get(key, key)
    path = WORKSPACE / rel
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """给前端的配置：API Key 掩码 + 布尔标记。"""
    data = dict(cfg or load())
    llm = dict(data.get("llm") or {})
    key = llm.get("api_key", "")
    llm["api_key_set"] = bool(key)
    llm["api_key"] = util.mask_key(key)
    data["llm"] = llm
    return data
