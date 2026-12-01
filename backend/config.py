"""配置加载与保存。API Key 支持环境变量覆盖。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = ROOT / "workspace"
CONFIG_PATH = WORKSPACE / "config.yaml"

DEFAULTS: dict[str, Any] = {
    "llm": {
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "temperature": 0.3,
        "max_tokens": 4096,
    },
    "server": {"host": "127.0.0.1", "port": 8765},
    "execution": {
        "mode": "supervised",
        "max_steps": 25,
        "max_concurrency": 3,
        "budget_usd": 0.0,
    },
    "paths": {
        "skills": "skills",
        "playbooks": "playbooks",
        "mcp": "mcp",
        "brain": "brain",
        "projects": "projects",
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict[str, Any]:
    data: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"config.yaml 解析失败: {exc}") from exc
    cfg = _deep_merge(DEFAULTS, data)
    env_key = os.environ.get("BRIGADE_API_KEY")
    if env_key:
        cfg["llm"]["api_key"] = env_key
    return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    current = load_config()
    # 避免把环境变量注入的 key 写回文件造成误解
    if "llm" in current and os.environ.get("BRIGADE_API_KEY"):
        current["llm"]["api_key"] = ""
    merged = _deep_merge(current, patch)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        yaml.safe_dump(merged, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return load_config()


def workspace_path(key: str) -> Path:
    cfg = load_config()
    rel = cfg["paths"].get(key, key)
    path = WORKSPACE / rel
    path.mkdir(parents=True, exist_ok=True)
    return path
