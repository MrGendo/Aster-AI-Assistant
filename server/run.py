"""从任意目录启动本地单进程服务。"""
import os

import uvicorn

from aster.api.app import create_app

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("ASTER_PORT", "8317")), log_level="info")
