#!/bin/bash
# 前端目录下的停止入口（薄封装）。
#
# 与 ./start.sh 对称：真正的停止逻辑在仓库根目录 ./stop.sh，
# 这里只做路径转发，保证在 frontend/ 下执行 `./stop.sh` 也能正确停服。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$ROOT/stop.sh" "$@"
