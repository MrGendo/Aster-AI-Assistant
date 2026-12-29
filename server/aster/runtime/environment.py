"""子进程环境按用途构造。工作目录和环境隔离不能代替操作系统沙箱。"""
import os
import re
import subprocess
from pathlib import Path

from ..config import DATA_DIR
from ..providers import router as provider

MODEL_WORKERS = {"browser_browse", "deep_research", "mem0_memory", "replay_grade"}


def command_env(*extra: str) -> dict[str, str]:
    keys = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TZ", "SSL_CERT_FILE", *extra)
    return {key: os.environ[key] for key in keys if key in os.environ}


def worker_env(name: str, sandbox: Path, draft: bool = False) -> dict[str, str]:
    env = command_env()
    env.update(ASTER_SANDBOX=str(sandbox), HOME=str(sandbox), PYTHONUTF8="1",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if not draft and name in MODEL_WORKERS:
        cfg = provider.provider_config()
        if not cfg["api_key"]:
            raise ValueError("该能力需要模型，请先配置模型环境变量并重启服务")
        env.update(ANTHROPIC_API_KEY=cfg["api_key"], ASTER_MODEL=cfg["model"],
                   ASTER_DATA_DIR=str(DATA_DIR), HOME=str(Path.home()))
        if cfg["base_url"]:
            env["ANTHROPIC_BASE_URL"] = cfg["base_url"]
    return env


def public_git_env(sandbox: Path) -> dict[str, str]:
    """公开仓库只复用 GitHub 对应的不带认证的本机代理，避免继承凭证助手和地址改写。"""
    env = worker_env("repo_analysis", sandbox)
    try:
        cfg = subprocess.run(
            ["git", "config", "--global", "--get-urlmatch", "http.proxy", "https://github.com/"],
            env=command_env("HOME", "XDG_CONFIG_HOME"), cwd=sandbox,
            capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return env
    proxy = cfg.stdout.strip()
    if cfg.returncode == 0 and re.fullmatch(
            r"(?:https?|socks5h?)://(?:localhost|127\.0\.0\.1|\[::1\]):[1-9][0-9]{0,4}/?", proxy):
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.proxy",
                   GIT_CONFIG_VALUE_0=proxy)
    return env
