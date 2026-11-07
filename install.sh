#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"
VENV_DIR="${RP_GATEWAY_VENV:-$ROOT_DIR/.venv}"
PYTHON_BIN="${RP_GATEWAY_PYTHON:-python3}"

green=$'\033[32m'
yellow=$'\033[33m'
red=$'\033[31m'
reset=$'\033[0m'

ok()   { printf '%s✓%s %s\n' "$green" "$reset" "$*"; }
warn() { printf '%s!%s %s\n' "$yellow" "$reset" "$*"; }
die()  { printf '%s✗%s %s\n' "$red" "$reset" "$*" >&2; exit 1; }
step() { printf '\n[%s] %s\n' "$1" "$2"; }

usage() {
  cat <<'EOF'
RP Gateway 安装入口

用法：
  ./install.sh                         检查并准备本地 Python 环境
  ./install.sh check                   只读检查主机工具链
  ./install.sh prepare                创建 .venv 并安装服务端依赖
  ./install.sh server [--prefix DIR]  将已提交源码暂存到 DIR，不启用生产服务
  ./install.sh android-build [debug|release]
                                       构建 APK 和 Magisk 模块，不自动猜测设备
  ./install.sh test                   运行服务端单元测试

环境变量：
  RP_GATEWAY_PYTHON=/path/to/python3
  RP_GATEWAY_VENV=/path/to/venv

所有涉及真实域名、账号、密钥、SIM 和设备的值都必须在部署主机本地配置。
EOF
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "缺少命令：$1"
}

python_version_check() {
  "$PYTHON_BIN" - <<'PY'
import sys
if sys.version_info < (3, 9):
    raise SystemExit('需要 Python 3.9 或更高版本')
print(f'Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')
PY
}

check() {
  step 1 "检查基础工具"
  require_cmd "$PYTHON_BIN"
  require_cmd git
  require_cmd curl
  require_cmd "$PYTHON_BIN"
  python_version_check
  if "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY
  then
    ok "Python 3.10+：支持短信服务和 Web Push"
  else
    warn "Python 3.9：支持短信服务；Web Push 依赖需要 Python 3.10+"
  fi
  ok "Python、Git、curl 可用"

  for optional in unzip zip adb java nginx asterisk; do
    if command -v "$optional" >/dev/null 2>&1; then
      ok "可选工具：${optional}"
    else
      warn "未找到可选工具：${optional}（只影响对应功能）"
    fi
  done

  if [ ! -f "$ROOT_DIR/requirements.txt" ]; then
    die "缺少 requirements.txt"
  fi
  ok "项目文件完整"
}

prepare() {
  check
  step 2 "创建 Python 虚拟环境"
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    "$PYTHON_BIN" -m venv "$VENV_DIR"
    ok "已创建 $VENV_DIR"
  else
    ok "复用 $VENV_DIR"
  fi

  "$VENV_DIR/bin/python" -m pip install --upgrade pip >/dev/null
  "$VENV_DIR/bin/python" -m pip install -r "$ROOT_DIR/requirements.txt"
  ok "Python 依赖已安装"

  chmod +x "$ROOT_DIR/install.sh"
  ok "安装入口已确认可执行"

  cat <<EOF

准备完成。进入环境：
  source "$VENV_DIR/bin/activate"

下一步按部署目标选择：
  服务端暂存：sudo "$ROOT_DIR/install.sh" server --prefix /opt/rp-gateway
  Android 构建："$ROOT_DIR/install.sh" android-build debug
  单元测试："$ROOT_DIR/install.sh" test
EOF
}

server_stage() {
  local prefix="$ROOT_DIR/.rp-gateway-stage"
  local force=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --prefix) [ "$#" -ge 2 ] || die "--prefix 需要目录"; prefix="$2"; shift 2 ;;
      --force) force=1; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done

  case "$prefix" in
    /|/etc|/usr|/opt) die "拒绝使用过于宽泛的目录：$prefix" ;;
  esac
  if [ -e "$prefix" ] && [ "$force" -ne 1 ]; then
    die "$prefix 已存在；如确认覆盖，请追加 --force"
  fi

  require_cmd git
  step 1 "暂存已提交源码"
  mkdir -p "$(dirname -- "$prefix")"
  local tmp
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/rp-gateway-stage.XXXXXX")"
  trap 'rm -rf "$tmp"' RETURN
  git -C "$ROOT_DIR" archive --format=tar HEAD | tar -x -C "$tmp"
  if [ "$force" -eq 1 ]; then rm -rf "$prefix"; fi
  mv "$tmp" "$prefix"
  trap - RETURN
  install -d -m 700 "$prefix/runtime"
  printf 'commit=%s\ninstalled_at=%s\n' \
    "$(git -C "$ROOT_DIR" rev-parse HEAD)" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
    > "$prefix/runtime/install-manifest"
  chmod 600 "$prefix/runtime/install-manifest"
  ok "源码已暂存到 $prefix"
  warn "未启用 systemd、未写入 Nginx/Asterisk、未创建或读取任何生产密钥"
}

android_build() {
  local variant="${1:-debug}"
  case "$variant" in debug|release) ;; *) die "构建类型只能是 debug 或 release" ;; esac
  [ -x "$ROOT_DIR/device/gsm2sip/build.sh" ] || die "找不到 Android 构建脚本"
  step 1 "构建 Android 网关（$variant）"
  (cd "$ROOT_DIR/device/gsm2sip" && SKIP_INSTALL=1 ./build.sh "$variant")
  ok "APK 和 Magisk 模块已生成；未自动安装到任何设备"
}

run_tests() {
  check
  step 1 "运行核心服务端单元测试"
  local runner="$PYTHON_BIN"
  if [ -x "$VENV_DIR/bin/python" ]; then runner="$VENV_DIR/bin/python"; fi
  (cd "$ROOT_DIR" && \
    "$runner" -m unittest discover -s phone-gateway -p 'test_gateway_sms.py' && \
    "$runner" -m unittest discover -s phone-gateway -p 'test_sms_dashboard.py')
  ok "核心短信存储、鉴权和控制台测试通过"
  warn "硬件、ADB、JDK、SIP 和浏览器媒体测试需在目标环境单独运行"
}

main() {
  local command="prepare"
  if [ "$#" -gt 0 ]; then command="$1"; shift; fi
  case "$command" in
    -h|--help|help) usage ;;
    check) check ;;
    prepare) prepare ;;
    server) server_stage "$@" ;;
    android-build) android_build "$@" ;;
    test|tests) run_tests ;;
    *) die "未知命令：$command（使用 --help 查看）" ;;
  esac
}

main "$@"
