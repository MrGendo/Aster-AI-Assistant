"""给能力传递所需配置。独立目录与环境变量白名单并不提供操作系统级隔离。"""
import os
from pathlib import Path

from ..config import DATA_DIR
from ..providers import router as provider

MODEL_WORKERS = {"deep_research", "browser_browse", "mem0_memory", "replay_grade"}


def worker_env(name: str, sandbox: Path, draft: bool = False) -> dict:
    allowed = {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    if not draft:
        allowed.update({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})
    env = {k: v for k, v in os.environ.items() if k in allowed}
    env.update(ASTER_SANDBOX=str(sandbox), HOME=str(sandbox), PYTHONUTF8="1", GIT_TERMINAL_PROMPT="0")
    if not draft and name in MODEL_WORKERS:
        cfg = provider.provider_config()
        if not cfg["api_key"]:
            raise RuntimeError("未配置模型")
        env.update(HOME=str(Path.home()), ASTER_DATA_DIR=str(DATA_DIR), ASTER_MODEL=cfg["model"],
                   ANTHROPIC_API_KEY=cfg["api_key"], ANTHROPIC_AUTH_TOKEN=cfg["api_key"])
        if cfg["base_url"]:
            env["ANTHROPIC_BASE_URL"] = cfg["base_url"]
    return env
