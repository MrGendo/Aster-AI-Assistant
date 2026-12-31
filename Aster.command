#!/bin/sh
set -eu
umask 077
CDPATH= cd -P "$(dirname "$0")"

python=.venvs/codex-test/bin/python
if [ ! -x "$python" ] || ! "$python" -c 'import apscheduler, fastapi, httpx, keyring, uvicorn, yaml' 2>/dev/null; then
    printf '%s\n' '缺少测试环境或服务依赖。请按 README 的 Codex 测试步骤，在项目目录运行以下命令。' \
        'python3 -m venv .venvs/codex-test' \
        '.venvs/codex-test/bin/python -m pip install -r server/requirements-dev.txt' >&2
    exit 1
fi
page=web/codex-test/dist/index.html
if [ "${ASTER_TOOL_SANDBOX:-}" = strict ] && [ -s web/autonomy/dist/index.html ]; then
    page=web/autonomy/dist/index.html
fi
[ -f "$page" ] || page=web/dist/index.html
if [ ! -s "$page" ]; then
    printf '%s\n' '缺少前端页面。请在项目目录运行以下命令后再启动。' \
        'pnpm --dir web install --frozen-lockfile --ignore-scripts' \
        'pnpm --dir web build --outDir codex-test/dist' >&2
    exit 1
fi
if [ "${ASTER_MODEL_DISABLED:-}" != 1 ] && ! command -v codex >/dev/null 2>&1; then
    printf '%s\n' '未找到 Codex CLI，仍可使用离线功能。请检查 PATH 和 ChatGPT 登录状态。' >&2
fi

export ASTER_PORT="${ASTER_PORT-8318}"
exec "$python" server/run.py --provider codex
