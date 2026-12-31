"""单进程启动。先确认模型来源和本地端口，再初始化数据目录。"""
import argparse
import errno
import os
import socket

HOST = "127.0.0.1"


def _create_app():
    # 导入配置即会创建数据目录，端口冲突时必须连这一步也跳过。
    from aster.api.app import create_app
    return create_app()


def main():
    parser = argparse.ArgumentParser(description="启动 Aster 本地服务")
    parser.add_argument("--provider", choices=["anthropic", "codex", "disabled"], help="选择模型来源")
    args = parser.parse_args()
    if args.provider:
        os.environ["ASTER_MODEL_PROVIDER"] = args.provider

    value = os.getenv("ASTER_PORT", "8317")
    if not (value.isascii() and value.isdecimal() and len(value) <= 5 and 1 <= int(value) <= 65535):
        parser.error("ASTER_PORT 必须是 1 到 65535 之间的整数")
    port = int(value)
    try:
        # 保留同一监听套接字交给 Uvicorn，避免检查后释放、启动时再被抢占。
        listener = socket.create_server((HOST, port))
    except OSError as exc:
        reason = "端口已被占用" if exc.errno == errno.EADDRINUSE else "无法监听端口"
        parser.error(f"{HOST}:{port} {reason}，请检查已有服务或用 ASTER_PORT 指定其他端口。")

    with listener:
        import uvicorn
        config = uvicorn.Config(_create_app(), host=HOST, port=port, log_level="info")
        print(f"启动完成后打开 http://{HOST}:{port}/ ，请保持终端窗口开启，按 Ctrl+C 停止。", flush=True)
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()
else:
    app = _create_app()
