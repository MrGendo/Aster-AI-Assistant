"""从任意目录启动本地单进程服务。模型选择必须在初始化数据目录前完成。"""
import argparse
import os

import uvicorn

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动 Aster 本地服务")
    parser.add_argument("--provider", choices=["anthropic", "codex", "disabled"], help="选择模型来源")
    args = parser.parse_args()
    if args.provider:
        os.environ["ASTER_MODEL_PROVIDER"] = args.provider

from aster.api.app import create_app

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("ASTER_PORT", "8317")), log_level="info")
