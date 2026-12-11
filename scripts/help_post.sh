#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${HELP_POST_PORT:-8092}"
SERIAL_PORT="${HELP_POST_SERIAL:-/dev/ttyACM0}"
BROKER="${HELP_POST_BROKER:-broker.emqx.io}"

usage() {
  cat <<'EOF'
社区无障碍求助按钮（UniKnect Gen1 Pro）一键运维脚本

用法:
  ./scripts/help_post.sh doctor           # 检查本地 Python/Node/串口与云端连通性
  ./scripts/help_post.sh flash            # 烧录固件至 STM32 /flash 并执行硬件自检后自动启动
  ./scripts/help_post.sh start            # 启动本地调度台 Web 服务 (http://127.0.0.1:8092)
  ./scripts/help_post.sh sim              # 启动零硬件仿真器（真实运行固件状态机与 MQTT）
  ./scripts/help_post.sh monitor          # 实时查看板卡串口运行日志
  ./scripts/help_post.sh verify [URL]     # 运行语法/单元测试与可选云端 HTTPS 验活
EOF
}

cmd="${1:-help}"
shift || true

case "$cmd" in
  doctor)
    echo "=== 环境体检 ==="
    python3 --version
    command -v node >/dev/null && node --version || echo "node: not installed"
    ls -l /dev/ttyACM* /dev/ttyUSB* 2>/dev/null || echo "serial: 未检测到开发板串口"
    python3 -c "import serial, pytest; print('pyserial + pytest OK')"
    ;;
  flash)
    python3 "$ROOT_DIR/tools/deploy_help_post.py" --port "$SERIAL_PORT" --run-test --reboot "$@"
    ;;
  start)
    python3 -u "$ROOT_DIR/server/help_post_server.py" \
      --host 127.0.0.1 \
      --port "$PORT" \
      --broker "$BROKER" \
      --seed-demo \
      "$@"
    ;;
  sim)
    python3 -u "$ROOT_DIR/server/simulate_help_post.py" --broker "$BROKER" "$@"
    ;;
  monitor)
    python3 -c "
import serial, sys
ser = serial.Serial('$SERIAL_PORT', 115200, timeout=0.5)
print('Monitoring $SERIAL_PORT (Ctrl-C to quit)...')
try:
    while True:
        d = ser.read(256)
        if d:
            sys.stdout.write(d.decode('utf-8', 'replace'))
            sys.stdout.flush()
except KeyboardInterrupt:
    pass
finally:
    ser.close()
"
    ;;
  verify)
    if [ "${1:-}" != "" ]; then
      python3 "$ROOT_DIR/tools/verify_help_post.py" --cloud-url "$1"
    else
      python3 "$ROOT_DIR/tools/verify_help_post.py"
    fi
    ;;
  *)
    usage
    ;;
esac
