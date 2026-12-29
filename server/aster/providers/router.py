# LLM Provider 层：默认 GLM（Anthropic 兼容端点），Anthropic 官方为备选
# 关键约束：不假定任何官方后端——base_url/model 全部来自配置（Phase 0 PoC-5 实测事实）
import json
import os
from pathlib import Path

from ..db import connect
from ..gateway.core import _get_setting
from ..security.keyring_store import get_secret

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"


def provider_config() -> dict:
    """显式环境变量优先，兼容旧安装的密钥链和选用的 Claude 配置"""
    config = {"api_key": "", "base_url": "", "model": os.getenv("ASTER_MODEL") or "glm-4.7"}
    if os.getenv("ASTER_MODEL_DISABLED") == "1":
        return config
    # 端点和密钥必须来自同一份配置，避免把已保存的凭证发送给其他服务。
    key = os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")
    if key:
        return dict(config, api_key=key, base_url=os.getenv("ANTHROPIC_BASE_URL", ""))
    if os.getenv("ASTER_USE_CLAUDE_SETTINGS") == "1":
        try:
            env = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8")).get("env", {})
            if env.get("ANTHROPIC_BASE_URL") and env.get("ANTHROPIC_AUTH_TOKEN"):
                return dict(config, api_key=env["ANTHROPIC_AUTH_TOKEN"], base_url=env["ANTHROPIC_BASE_URL"])
        except (AttributeError, OSError, ValueError):
            pass
        return config
    key = get_secret("provider.api_key")
    if not key:
        return config
    conn = connect()
    try:
        return {"api_key": key,
                "base_url": _get_setting(conn, "provider.base_url", ""),
                "model": os.getenv("ASTER_MODEL") or _get_setting(conn, "provider.model", "glm-4.7")}
    finally:
        conn.close()


def available() -> bool:
    cfg = provider_config()
    return bool(cfg["api_key"])


def chat(messages: list[dict], system: str | None = None, max_tokens: int = 2048) -> str:
    """单轮补全（Phase 1 够用：意图理解与交付生成都是一问一答）"""
    return chat_with_usage(messages, system, max_tokens)[0]


def chat_with_usage(messages: list[dict], system: str | None = None,
                    max_tokens: int = 2048) -> tuple[str, int]:
    """带 token 用量的补全（成本护栏记账用）：返回 (文本, input+output tokens)"""
    import anthropic

    cfg = provider_config()
    if not cfg["api_key"]:
        raise RuntimeError("尚未配置模型，请设置模型环境变量后重启")
    try:
        with anthropic.Anthropic(api_key=cfg["api_key"], base_url=cfg["base_url"] or None,
                                 timeout=90, max_retries=1) as client:
            resp = client.messages.create(model=cfg["model"], max_tokens=max_tokens,
                                          system=system or "", messages=messages)
    except anthropic.APIError as exc:
        raise RuntimeError(f"模型请求失败（{type(exc).__name__}），请检查网络、端点和凭证") from None
    used = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
    return "".join(b.text for b in resp.content if b.type == "text"), used
