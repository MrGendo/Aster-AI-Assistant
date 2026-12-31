#!/bin/sh
# 自主运行实例使用专用目录和严格沙箱，绝不修改其他实例的启动参数。
set -eu
umask 077
CDPATH= cd -P "$(dirname "$0")"
export ASTER_TOOL_SANDBOX=strict
export ASTER_PORT="${ASTER_PORT-8320}"
export ASTER_DATA_DIR="${ASTER_DATA_DIR:-$PWD/data/autonomy}"
if [ ! -s web/autonomy/dist/index.html ]; then
    printf '%s\n' '请先按 README 准备 Codex 环境并构建自主运行页面。' \
        'pnpm --dir web build --outDir autonomy/dist' >&2
    exit 1
fi
exec ./Aster.command
