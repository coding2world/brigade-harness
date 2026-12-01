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

# 运行数据目录：默认 harness/.runtime；``HARNESS_RUNTIME_DIR`` 可指向副本。
# 用途：① 迁移演练（migrate.py --root 之外的一种方式）；② 测试套件隔离，
# 避免「回归脚本要起进程抢锁」与「本机正在跑的实例」互相拦截。
RUNTIME_DIR = Path(os.environ.get("HARNESS_RUNTIME_DIR") or (ROOT / ".runtime"))

DEFAULTS: dict[str, Any] = {
    "llm": {
        # openai = 任何 OpenAI 兼容接口（DeepSeek / Ollama / vLLM …）；anthropic = Messages API
        "provider": "openai",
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
        # 「以脚本为参数」的执行（python3 x.py / pytest / node x.js / go run）等价于
        # 在本机运行任意代码，默认关闭；开启需管理员显式确认（FR-09）。
        "allow_interpreters": False,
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
    execution = dict(data.get("execution") or {})
    execution["allow_interpreters"] = allow_interpreters(execution)
    data["execution"] = execution
    return data


# ===================================================================== 执行策略
INTERPRETER_ENV = "HARNESS_ALLOW_INTERPRETERS"


def env_flag(name: str, default: bool = False) -> bool:
    """读布尔型环境变量（"1"/"true"/"yes"/"on" 为真）。"""
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return util.as_bool(value, default)


def allow_interpreters(execution: dict[str, Any] | None = None) -> bool:
    """解释器执行是否放行：环境变量 > 传入的 execution 段 > 落盘配置。

    环境变量优先，是为了运维在紧急情况下能临时开启/强制关闭（重启生效），
    不必去改 JSON；业务侧（工具闸门、设置页、启动横幅）统一走这一个判断。
    """
    env = os.environ.get(INTERPRETER_ENV)
    if env is not None and env.strip() != "":
        return util.as_bool(env, False)
    section = execution if isinstance(execution, dict) else (load().get("execution") or {})
    return util.as_bool(section.get("allow_interpreters"), False)
