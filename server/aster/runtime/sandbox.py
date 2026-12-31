"""严格模式仅隔离两个本地计算工具的子进程，不覆盖服务进程或模型 CLI。"""
import json
import os
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from ..config import CAPABILITIES_DIR

ALLOWED = frozenset({"text_stats", "hot_news_digest"})
_MAC = "/usr/bin/sandbox-exec"
_LINUX = "/usr/bin/bwrap"


class SandboxError(RuntimeError):
    """隔离失败时只返回固定原因，不暴露宿主路径或子进程日志。"""


def enabled() -> bool:
    # 拼写错误也不能变成普通执行。
    return os.getenv("ASTER_TOOL_SANDBOX", "off") != "off"


def backend() -> str:
    return {"darwin": "sandbox-exec", "linux": "bubblewrap"}.get(sys.platform, "unsupported")


# 不加载用户环境、.pth 或 sitecustomize，只挂载运行时和分词词典。
_BOOT = ("import runpy,sys; sys.path.append(sys.argv.pop(1)); "
         "runpy.run_path(sys.argv[1], run_name='__main__')")
_FLAGS = ["-I", "-S", "-B", "-X", "utf8", "-c", _BOOT]

# 路径用 -D 参数传递，不把项目名、临时目录等拼进规则语法。
_PROFILE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-exec (literal (param "EXE") (param "APP")))
(allow file-read-metadata
 (path-ancestors (param "EXE") (param "APP") (param "WORK") (param "JIEBA") (param "SCRIPT")))
(allow file-read* file-map-executable
 (subpath "/System/Library")
 (subpath "/usr/lib")
 (literal (param "EXE") (param "APP") (param "FRAMEWORK"))
 (subpath (param "STDLIB")))
(allow file-read* (literal (param "SCRIPT") (param "SITE")) (subpath (param "JIEBA")))
(allow file-read* file-write* (subpath (param "WORK")))
"""


def _command(script: Path, work: Path) -> tuple[list, dict]:
    work = work.resolve()
    env = {"HOME": str(work), "TMPDIR": str(work), "ASTER_SANDBOX": str(work)}
    exe = Path(sys.executable).resolve()
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    site = Path(sysconfig.get_path("purelib")).resolve()
    if backend() == "sandbox-exec":
        base = Path(sys.base_prefix).resolve()
        paths = {"EXE": exe, "APP": base / "Resources/Python.app/Contents/MacOS/Python",
                 "FRAMEWORK": base / "Python", "STDLIB": stdlib, "SITE": site, "JIEBA": site / "jieba",
                 "SCRIPT": script, "WORK": work}
        return [_MAC, *(f"-D{k}={v}" for k, v in paths.items()), "-p", _PROFILE,
                str(exe), *_FLAGS, str(site), str(script)], env
    if backend() != "bubblewrap":
        raise SandboxError("当前平台不支持工具沙箱")

    # 独立网络和文件系统，不映射宿主根目录、用户目录或 /proc。宿主只开放本次工作目录写入。
    cmd = [_LINUX, "--die-with-parent", "--unshare-all", "--cap-drop", "ALL", "--clearenv"]
    for path in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/dev/null"):
        if Path(path).exists():
            cmd += ["--ro-bind", path, path]
    # 官方 Python 镜像和部分独立发行版的 libpython 不在系统库目录中。
    library = sysconfig.get_config_var("INSTSONAME")
    libdir = sysconfig.get_config_var("LIBDIR")
    if libdir and library and (lib := Path(libdir) / library).is_file():
        cmd += ["--ro-bind", str(lib), f"/runtime/lib/{lib.name}", "--setenv", "LD_LIBRARY_PATH", "/runtime/lib"]
    cmd += ["--ro-bind", str(exe), "/runtime/bin/python",
            "--ro-bind", str(stdlib), f"/runtime/lib/{stdlib.name}",
            "--ro-bind", str(site / "jieba"), "/site/jieba",
            "--ro-bind", str(script), "/tool.py", "--bind", str(work), "/work",
            "--remount-ro", "/", "--chdir", "/work"]
    for key in env:
        cmd += ["--setenv", key, "/work"]
    return [*cmd, "--", "/runtime/bin/python", *_FLAGS, "/site", "/tool.py"], env


_PROBE = """import json, socket, sys, jieba
from pathlib import Path
private, port = json.load(sys.stdin)
Path("ok").write_text("ok")
assert Path("ok").read_text() == "ok"
for check in (lambda: Path(private).read_text(),
              lambda: Path(private).write_text("changed"),
              lambda: socket.create_connection(("127.0.0.1", port), timeout=1)):
    try:
        check()
    except OSError:
        continue
    sys.exit(1)
print("ok")
"""


@lru_cache(maxsize=2)
def _probe(engine: str, minute: int) -> str:
    """实际验证允许和拒绝的操作，端口与文件均临时创建。探测失败只影响严格工具。"""
    if engine == "unsupported":
        return "当前平台不支持工具沙箱"
    try:
        with tempfile.TemporaryDirectory() as tmp, socket.create_server(("127.0.0.1", 0)) as listener:
            root = Path(tmp).resolve()
            work = root / "work"
            work.mkdir(mode=0o700)
            private = root / "private"
            private.write_text("private")
            script = root / "probe.py"
            script.write_text(_PROBE)
            cmd, env = _command(script, work)
            result = subprocess.run(cmd, env=env, cwd=work, timeout=5, check=False,
                                    input=json.dumps([str(private), listener.getsockname()[1]]).encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if result.returncode == 0 and result.stdout.strip() == b"ok" and private.read_text() == "private":
                return ""
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return f"{engine} 工具沙箱自检未通过，请检查系统支持和 Python 依赖，已阻止严格模式执行"


def status() -> dict:
    engine = backend()
    if enabled() and os.getenv("ASTER_TOOL_SANDBOX") != "strict":
        reason = "ASTER_TOOL_SANDBOX 仅支持 strict 或 off，已阻止工具执行"
    else:
        reason = _probe(engine, int(time.monotonic() // 60))
    return {"enabled": enabled(), "backend": engine, "available": not reason,
            "allowed": sorted(ALLOWED), "reason": reason}


def prepare(name: str, script: Path, work: Path) -> tuple[list, dict]:
    if name not in ALLOWED or script.resolve() != CAPABILITIES_DIR.resolve() / name / "run.py":
        raise SandboxError("严格工具沙箱只支持内置文本统计和本地日报整理")
    state = status()
    if not state["enabled"] or not state["available"]:
        raise SandboxError(state["reason"] or "严格工具沙箱未启用")
    return _command(script, work)
