#!/usr/bin/env bash
# =============================================================================
# AI Manhua Studio — 云端 GPU 一键启动脚本（cloud_hq 档位）
# =============================================================================
# 行为契约：
#   1. 加载云端环境配置（默认 backend/.env，可通过 --env-file 指定）；
#   2. 启动前强制执行 `python -m app.cli.preflight --profile cloud_hq`；
#   3. 只要体检返回红灯（非 0 退出码），立刻中止并提示修复项，绝不拉起服务；
#   4. 体检通过（ok 或 warn）后拉起后端 FastAPI 与前端 Vite 服务，并校验存活。
#
# 用法：
#   bash deploy/start_cloud.sh
#   bash deploy/start_cloud.sh --env-file backend/.env
#   bash deploy/start_cloud.sh --preview             # 前端以构建后的静态预览模式启动
#   bash deploy/start_cloud.sh --skip-llm-network    # 离线体检（仍校验 Key 与 ComfyUI）
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BACKEND_DIR="${PROJECT_ROOT}/backend"
FRONTEND_DIR="${PROJECT_ROOT}/frontend"

ENV_FILE="${CLOUD_ENV_FILE:-${BACKEND_DIR}/.env}"
FRONTEND_MODE="${CLOUD_FRONTEND_MODE:-dev}"
PREFLIGHT_PROFILE="cloud_hq"
PREFLIGHT_EXTRA_ARGS=()

usage() {
  cat <<'EOF'
用法: bash deploy/start_cloud.sh [选项]

选项:
  --env-file PATH       指定环境变量文件（默认: backend/.env）
  --preview             前端构建后以 vite preview 启动（默认: dev）
  --skip-llm-network    透传给启动前体检，跳过 LLM 联网探测（配置项仍强制检查）
  -h, --help            显示帮助信息

说明:
  本脚本启动前会强制执行:
    python -m app.cli.preflight --profile cloud_hq
  若体检存在红灯（error），脚本会立即中止并提示修复项。
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "❌ 参数错误：--env-file 需要指定文件路径" >&2
        exit 2
      fi
      ENV_FILE="$2"
      shift 2
      ;;
    --preview)
      FRONTEND_MODE="preview"
      shift
      ;;
    --skip-llm-network)
      PREFLIGHT_EXTRA_ARGS+=("--skip-llm-network")
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "❌ 未知参数：$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

echo "================================================================"
echo "AI Manhua Studio · 云端 GPU 一键启动（Profile: ${PREFLIGHT_PROFILE}）"
echo "项目根目录: ${PROJECT_ROOT}"
echo "================================================================"

# -----------------------------------------------------------------------------
# 1. 加载环境变量（严禁缺失配置静默降级）
# -----------------------------------------------------------------------------
if [[ "${ENV_FILE}" != /* ]]; then
  ENV_FILE="$(pwd)/${ENV_FILE}"
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "❌ 未找到环境配置文件：${ENV_FILE}" >&2
  echo "   请先按以下两步初始化云端配置（严禁将真实密钥提交到 Git）：" >&2
  echo "   1) cp deploy/.env.cloud.example backend/.env" >&2
  echo "   2) 编辑 backend/.env，填写真实的 DEEPSEEK_API_KEY 与 COMFYUI_BASE_URL" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

# 强制本启动脚本使用 cloud_hq 档位，避免 .env 残留 local_dev 导致隐式降级
export PROFILE_NAME="${PREFLIGHT_PROFILE}"
export MANHUA_PROFILE_NAME="${PREFLIGHT_PROFILE}"

BACKEND_HOST="${CLOUD_BACKEND_HOST:-0.0.0.0}"
BACKEND_PORT="${CLOUD_BACKEND_PORT:-8000}"
FRONTEND_HOST="${CLOUD_FRONTEND_HOST:-0.0.0.0}"
FRONTEND_PORT="${CLOUD_FRONTEND_PORT:-5173}"
LOG_DIR="${CLOUD_LOG_DIR:-/tmp/manhua_cloud}"

# -----------------------------------------------------------------------------
# 2. 解析 Python 解释器
# -----------------------------------------------------------------------------
PYTHON_BIN=""
if [[ -n "${CLOUD_PYTHON_BIN:-}" && -x "${CLOUD_PYTHON_BIN}" ]]; then
  PYTHON_BIN="${CLOUD_PYTHON_BIN}"
elif [[ -x "${BACKEND_DIR}/.venv/bin/python" ]]; then
  PYTHON_BIN="${BACKEND_DIR}/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python)"
else
  echo "❌ 未找到可用的 Python 解释器。" >&2
  echo "   请先在 backend/ 目录创建虚拟环境并安装依赖：" >&2
  echo "   cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

# -----------------------------------------------------------------------------
# 3. 强制运行启动前环境体检（红灯即中止）
# -----------------------------------------------------------------------------
echo ""
echo "🔍 [1/3] 正在执行启动前环境体检（python -m app.cli.preflight --profile ${PREFLIGHT_PROFILE}）..."
echo ""

PREFLIGHT_CMD=("${PYTHON_BIN}" -m app.cli.preflight --profile "${PREFLIGHT_PROFILE}")
if [[ ${#PREFLIGHT_EXTRA_ARGS[@]} -gt 0 ]]; then
  PREFLIGHT_CMD+=("${PREFLIGHT_EXTRA_ARGS[@]}")
fi

PREFLIGHT_EXIT=0
(
  cd "${BACKEND_DIR}"
  "${PREFLIGHT_CMD[@]}"
) || PREFLIGHT_EXIT=$?

if [[ ${PREFLIGHT_EXIT} -ne 0 ]]; then
  echo "" >&2
  echo "================================================================" >&2
  echo "❌ 启动前体检未通过（退出码 ${PREFLIGHT_EXIT}），已中止启动，未拉起后端与前端服务。" >&2
  echo "请根据上方体检报告中的「· 缺失」与「→ 修复」逐项处理后重试：" >&2
  echo "  • 检查 ${ENV_FILE} 中的 DEEPSEEK_API_KEY（不可为占位符）与 COMFYUI_BASE_URL" >&2
  echo "  • 确认云端 ComfyUI 已启动，且 SDXL / Wan2.1 节点与权重已放入对应 models/ 目录" >&2
  echo "  • 确认本机已安装 ffmpeg / ffprobe，且 data/、deliverables/、output/ 挂载卷可写" >&2
  echo "  • 修复后可单独复检：cd backend && ${PYTHON_BIN} -m app.cli.preflight --profile ${PREFLIGHT_PROFILE}" >&2
  echo "================================================================" >&2
  exit "${PREFLIGHT_EXIT}"
fi

echo ""
echo "✅ 环境体检通过（cloud_hq），准备拉起后端与前端服务..."

# -----------------------------------------------------------------------------
# 4. 检查前端运行依赖与准备日志目录
# -----------------------------------------------------------------------------
if ! command -v npm >/dev/null 2>&1; then
  echo "❌ 未检测到 npm，无法启动前端服务。请先安装 Node.js 20+ 与 npm。" >&2
  exit 1
fi

if [[ ! -d "${FRONTEND_DIR}/node_modules" ]]; then
  echo "❌ 未检测到 frontend/node_modules，请先安装前端依赖：" >&2
  echo "   cd frontend && npm install" >&2
  exit 1
fi

mkdir -p "${LOG_DIR}"
BACKEND_LOG="${LOG_DIR}/backend.log"
FRONTEND_LOG="${LOG_DIR}/frontend.log"
BACKEND_PID_FILE="${LOG_DIR}/backend.pid"
FRONTEND_PID_FILE="${LOG_DIR}/frontend.pid"

if [[ "${FRONTEND_MODE}" == "preview" ]]; then
  echo ""
  echo "📦 正在构建前端生产静态资源（preview 模式）..."
  (
    cd "${FRONTEND_DIR}"
    npm run build > "${FRONTEND_LOG}" 2>&1
  ) || {
    echo "❌ 前端生产构建失败，已中止启动（未拉起后端与前端服务），日志如下：" >&2
    tail -n 40 "${FRONTEND_LOG}" >&2 || true
    exit 1
  }
fi

# -----------------------------------------------------------------------------
# 5. 拉起后端（FastAPI / Uvicorn）
# -----------------------------------------------------------------------------
echo ""
echo "🚀 [2/3] 正在启动后端服务（FastAPI · ${BACKEND_HOST}:${BACKEND_PORT}）..."
(
  cd "${BACKEND_DIR}"
  nohup "${PYTHON_BIN}" -m uvicorn main:app \
    --host "${BACKEND_HOST}" \
    --port "${BACKEND_PORT}" \
    > "${BACKEND_LOG}" 2>&1 &
  echo $! > "${BACKEND_PID_FILE}"
)
BACKEND_PID="$(cat "${BACKEND_PID_FILE}")"

# -----------------------------------------------------------------------------
# 6. 拉起前端（Vite dev 或 preview）
# -----------------------------------------------------------------------------
echo "🎨 [3/3] 正在启动前端服务（Vite ${FRONTEND_MODE} · ${FRONTEND_HOST}:${FRONTEND_PORT}）..."
if [[ "${FRONTEND_MODE}" == "preview" ]]; then
  (
    cd "${FRONTEND_DIR}"
    nohup npm run preview -- --host "${FRONTEND_HOST}" --port "${FRONTEND_PORT}" \
      >> "${FRONTEND_LOG}" 2>&1 &
    echo $! > "${FRONTEND_PID_FILE}"
  )
else
  (
    cd "${FRONTEND_DIR}"
    nohup npm run dev -- --host "${FRONTEND_HOST}" --port "${FRONTEND_PORT}" \
      > "${FRONTEND_LOG}" 2>&1 &
    echo $! > "${FRONTEND_PID_FILE}"
  )
fi
FRONTEND_PID="$(cat "${FRONTEND_PID_FILE}")"

# -----------------------------------------------------------------------------
# 7. 启动存活校验
# -----------------------------------------------------------------------------
sleep 3

if ! kill -0 "${BACKEND_PID}" 2>/dev/null; then
  echo "❌ 后端进程（PID ${BACKEND_PID}）启动后异常退出，最近日志如下：" >&2
  tail -n 40 "${BACKEND_LOG}" >&2 || true
  exit 1
fi

if ! kill -0 "${FRONTEND_PID}" 2>/dev/null; then
  echo "❌ 前端进程（PID ${FRONTEND_PID}）启动后异常退出，正在清理已拉起的后端进程（PID ${BACKEND_PID}）..." >&2
  kill "${BACKEND_PID}" 2>/dev/null || true
  echo "最近前端日志如下：" >&2
  tail -n 40 "${FRONTEND_LOG}" >&2 || true
  exit 1
fi

echo ""
echo "================================================================"
echo "✅ AI Manhua Studio（cloud_hq）已启动完成！"
echo "   后端 API : http://${BACKEND_HOST}:${BACKEND_PORT}  (PID: ${BACKEND_PID})"
echo "   前端界面 : http://${FRONTEND_HOST}:${FRONTEND_PORT}  (PID: ${FRONTEND_PID})"
echo "   后端日志 : ${BACKEND_LOG}"
echo "   前端日志 : ${FRONTEND_LOG}"
echo ""
echo "💡 云端访问建议（推荐通过 SSH 隧道映射到本地，与前端默认 API 与 CORS 一致）："
echo "   ssh -CNg -L ${FRONTEND_PORT}:127.0.0.1:${FRONTEND_PORT} -L ${BACKEND_PORT}:127.0.0.1:${BACKEND_PORT} user@your-gpu-host"
echo "   然后在本地浏览器打开: http://localhost:${FRONTEND_PORT}"
echo ""
echo "🛑 停止服务："
echo "   ./stop.sh  或  kill ${BACKEND_PID} ${FRONTEND_PID}"
echo "================================================================"
