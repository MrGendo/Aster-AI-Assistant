# 全局配置：路径与环境开关
# Phase 1 以 dev 形态优先：数据默认落在仓库 data/ 下，可用 ASTER_DATA_DIR 覆写（正式部署再切平台目录）
import os
import sys
from pathlib import Path

# 仓库根目录 = server/ 的上一级
ROOT = Path(__file__).resolve().parent.parent.parent

# Codex 测试默认隔离会话、定时任务和记忆，不读取日常实例的数据。
_default_dir = ROOT / "data"
if os.getenv("ASTER_MODEL_PROVIDER") == "codex":
    _default_dir /= "codex-test"
DATA_DIR = Path(os.environ.get("ASTER_DATA_DIR", _default_dir)).expanduser().resolve()
DB_PATH = DATA_DIR / "aster.db"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
SANDBOX_DIR = DATA_DIR / "sandboxes"
RUNS_DIR = DATA_DIR / "runs"
LOG_DIR = DATA_DIR / "logs"
CAPABILITIES_DIR = ROOT / "capabilities"

# 能力工作进程统一用同一个解释器（venv 内），保证依赖一致
WORKER_PYTHON = Path(os.environ.get("ASTER_WORKER_PYTHON", sys.executable)).absolute()

KEYCHAIN_SERVICE = "com.aster.platform"

for _d in (DATA_DIR, SANDBOX_DIR, RUNS_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)
