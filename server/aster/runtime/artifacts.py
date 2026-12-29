"""交付物读取边界。步骤的内联说明不能当作文件名直接打开。"""
from pathlib import Path

from ..config import DATA_DIR, RUNS_DIR


def artifact_path(ref: str) -> Path | None:
    if not ref or len(ref) > 1024 or "\x00" in ref:
        return None
    try:
        path = Path(ref).resolve()
        for root, suffix in ((RUNS_DIR, ".json"), (DATA_DIR / "reports", ".md")):
            base = root.resolve()
            if (base.is_relative_to(DATA_DIR.resolve()) and path.is_relative_to(base)
                    and path.suffix == suffix and path.is_file()):
                return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None
