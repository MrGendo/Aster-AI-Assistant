"""只有本地执行器写入的结果 JSON 和报告可作为下载、步骤预览或续跑输入。"""
import json
from pathlib import Path
from uuid import uuid4

from ..config import DATA_DIR, RUNS_DIR


def artifact(ref: str) -> Path:
    try:
        path = Path(ref).resolve()
    except (ValueError, RuntimeError, OSError) as exc:
        raise PermissionError("产物路径无效") from exc
    root = DATA_DIR.resolve()
    if ((path.name == "result.json" and path.is_relative_to(root / "runs"))
            or (path.suffix == ".md" and path.parent == root / "reports")):
        return path
    raise PermissionError("只允许访问任务结果与报告")


def write_result(task_id, value: dict) -> str:
    directory = RUNS_DIR / f"t{task_id or 'adhoc'}_{uuid4().hex}"
    directory.mkdir(parents=True)
    path = directory / "result.json"
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return str(path)


def read_result(ref: str) -> dict:
    path = artifact(ref)
    if path.suffix != ".json":
        raise ValueError("不是 JSON 产物")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("任务结果格式错误")
    return value
