#!/bin/bash
# 前端目录下的启动入口（薄封装）。
#
# 为什么需要它：仓库的启停逻辑只有一份，放在仓库根目录（./start.sh / ./stop.sh）。
# 但常见的验证/联调命令是「先 cd frontend 再跑构建」：
#     cd frontend && npm run build && ./start.sh
# 这时 `./start.sh` 会按「当前目录」解析到 frontend/ 下，指向不存在的文件，
# 得到 `/bin/sh: ./start.sh: No such file or directory`。
# 这里只做路径转发，不复制任何启停逻辑，避免两份脚本行为漂移。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$ROOT/start.sh" "$@"
