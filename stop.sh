#!/bin/bash
# AI Manhua Studio 一键关闭
set -u

stop_service() {
    local name="$1"
    local port="$2"
    local pids

    pids=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
    if [ -z "$pids" ]; then
        echo "   $name 未运行"
        return
    fi

    for pid in $pids; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    for _ in {1..60}; do
        pids=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
        if [ -z "$pids" ]; then
            echo "   $name 已关闭"
            return
        fi
        sleep 0.5
    done
    echo "   $name 未能正常退出；为避免误杀进程，未强制终止"
}

echo "🛑 关闭项目服务..."
stop_service "后端" 8000
stop_service "前端" 5173
echo "   不会按端口关闭 ComfyUI；后端退出时只清理本应用启动的实例"
echo "✅ 停止信号已发送"
