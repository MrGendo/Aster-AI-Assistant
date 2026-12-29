"""Anthropic 兼容模型。一次只使用同一来源的密钥和端点，避免错发凭证。"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from ..db import connect
from ..gateway.core import _get_setting
from ..security.keyring_store import get_secret

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"


def provider_config() -> dict:
    cfg = {"api_key": "", "base_url": "", "model": os.getenv("ASTER_MODEL") or "glm-4.7"}
    if os.getenv("ASTER_MODEL_DISABLED") == "1":
        return cfg
    key = os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")
    if key or os.getenv("ANTHROPIC_BASE_URL"):
        return {**cfg, "api_key": key or "", "base_url": os.getenv("ANTHROPIC_BASE_URL", "")}

    # 保留旧安装中已经保存的配对，不再启动时自动导入第三方配置。
    key = get_secret("provider.api_key")
    if key:
        conn = connect()
        try:
            return {
                "api_key": key, "base_url": _get_setting(conn, "provider.base_url", ""),
                "model": os.getenv("ASTER_MODEL") or _get_setting(conn, "provider.model", cfg["model"]),
            }
        finally:
            conn.close()
    if os.getenv("ASTER_USE_CLAUDE_SETTINGS") == "1":
        try:
            env = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8")).get("env", {})
            if env.get("ANTHROPIC_BASE_URL") and env.get("ANTHROPIC_AUTH_TOKEN"):
                cfg.update(api_key=env["ANTHROPIC_AUTH_TOKEN"], base_url=env["ANTHROPIC_BASE_URL"])
        except (AttributeError, ValueError, OSError):
            pass
    return cfg


def public_config() -> dict:
    cfg = provider_config()
    # 端点可能含认证信息、查询参数或私有路由，只展示主机名。
    try:
        host = urlsplit(cfg["base_url"]).hostname
    except ValueError:
        host = "端点无效"
    return {"has_key": bool(cfg["api_key"]), "base_url": host or "官方默认", "model": cfg["model"]}


def available() -> bool:
    return bool(provider_config()["api_key"])


def chat(messages: list[dict], system: str | None = None, max_tokens: int = 2048) -> str:
    return chat_with_usage(messages, system, max_tokens)[0]


def chat_with_usage(messages: list[dict], system: str | None = None,
                    max_tokens: int = 2048) -> tuple[str, int]:
    """返回文本和用量。不得把 SDK 的原始请求、认证头或服务端响应写入日志。"""
    cfg = provider_config()
    if not cfg["api_key"]:
        raise RuntimeError("未配置模型，请设置模型环境变量后重启服务")
    import anthropic

    try:
        with anthropic.Anthropic(api_key=cfg["api_key"], base_url=cfg["base_url"] or None,
                                 timeout=90.0, max_retries=1) as client:
            resp = client.messages.create(model=cfg["model"], max_tokens=max_tokens,
                                          system=system or "", messages=messages)
    except Exception as exc:
        raise RuntimeError(f"模型调用失败（{type(exc).__name__}），请检查端点、模型和凭证") from None
    used = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
    return "".join(b.text for b in resp.content if b.type == "text"), used
