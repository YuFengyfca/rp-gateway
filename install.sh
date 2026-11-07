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
  ./install.sh quickstart              准备依赖、生成本地运行文件并预览网页
  ./install.sh check                   只读检查主机工具链
  ./install.sh prepare                 创建 .venv 并安装服务端依赖
  ./install.sh init                    生成单个本地运行文件（不写入 Git）
  ./install.sh preview [--port PORT]   本地预览电话／短信网页（只读 UI）
  ./install.sh production-check [--strict]
                                       列出上线前缺项；--strict 缺项时返回非零
  ./install.sh server [--prefix DIR] [--source-sha256 HEX]
                                       暂存源码并写入版本／源码指纹，不启用生产服务
  ./install.sh android-build [debug|release]
                                       自动选择语音网关；缺少时回退到短信网关
  ./install.sh android-build sms [debug|release]
                                       明确构建短信网关 APK
  ./install.sh test                    运行服务端单元测试

环境变量：
  RP_GATEWAY_PYTHON=/path/to/python3
  RP_GATEWAY_VENV=/path/to/venv
  RP_GATEWAY_RUNTIME=/path/to/runtime-dir
  RP_GATEWAY_SOURCE_SHA256=<64-hex-digest>

quickstart、preview 和 init 不需要域名、PBX、SIM 或设备密钥。
真实远程通话上线前，仍需在部署主机本地配置这些值；它们不会写入 Git。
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
  if command -v git >/dev/null 2>&1; then
    ok "Git 可用（用于记录源码提交）"
  else
    warn "未找到 Git；ZIP 源码仍可安装，但不会记录提交号"
  fi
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
  ok "Python 可用"
  if command -v curl >/dev/null 2>&1; then ok "可选工具：curl"; else warn "未找到 curl（只影响部分联调脚本）"; fi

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
  if ! "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import venv
PY
  then
    die "当前 Python 缺少 venv 模块；Ubuntu/Debian 请先安装 python3-venv（或对应版本的 python3.X-venv），macOS 请使用完整 Python 安装。"
  fi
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
  本地预览："$ROOT_DIR/install.sh" init && "$ROOT_DIR/install.sh" preview
  服务端暂存：sudo "$ROOT_DIR/install.sh" server --prefix /opt/rp-gateway
  Android 构建："$ROOT_DIR/install.sh" android-build debug
  单元测试："$ROOT_DIR/install.sh" test
EOF
}

runtime_dir() {
  printf '%s\n' "${RP_GATEWAY_RUNTIME:-$ROOT_DIR/.rp-gateway-runtime}"
}

random_secret() {
  "$PYTHON_BIN" - <<'PY'
import secrets
print(secrets.token_urlsafe(32))
PY
}

init_runtime() {
  local dir file force=0
  dir="$(runtime_dir)"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --force) force=1; shift ;;
      -h|--help) printf '用法：./install.sh init [--force]\n'; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done
  file="$dir/install.env"
  if [ -e "$file" ] && [ "$force" -ne 1 ]; then
    ok "复用已有本地运行文件：$file"
    return 0
  fi
  require_cmd "$PYTHON_BIN"
  install -d -m 700 "$dir"
  umask 077
  cat > "$file" <<EOF
# RP Gateway 本地安装状态（不会被服务自动当作生产配置）
# 生产上线时只需把真实值填入本文件，再由部署脚本映射到服务配置。
RP_GATEWAY_MODE=local
RP_GATEWAY_BIND=127.0.0.1
RP_GATEWAY_PREVIEW_PORT=8787
RP_GATEWAY_OWNER_SECRET=$(random_secret)
RP_GATEWAY_DEVICE_AUTH_SECRET=$(random_secret)
RP_GATEWAY_PUBLIC_ORIGIN=
RP_GATEWAY_HTTPS_CERT=
RP_GATEWAY_HTTPS_KEY=
RP_GATEWAY_PBX_ENDPOINT=
RP_GATEWAY_PBX_USERNAME=
RP_GATEWAY_PBX_PASSWORD=
RP_GATEWAY_DEVICE_AUTH_FILE=
RP_GATEWAY_CONFIG_FILE=
EOF
  chmod 600 "$file"
  ok "已生成单个本地运行文件：$file"
  warn "文件中的空值是上线前唯一需要补齐的生产项；不要提交到 Git"
}

preview() {
  local host=127.0.0.1 port=8787
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --host) [ "$#" -ge 2 ] || die "--host 需要地址"; host="$2"; shift 2 ;;
      --port) [ "$#" -ge 2 ] || die "--port 需要数字"; port="$2"; shift 2 ;;
      -h|--help) printf '用法：./install.sh preview [--host 127.0.0.1] [--port 8787]\n'; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done
  case "$port" in *[!0-9]*|'') die "端口必须是数字" ;; esac
  [ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || die "端口必须在 1024-65535 之间"
  [ -d "$ROOT_DIR/phone-gateway/rp" ] || die "缺少 phone-gateway/rp 网页目录"
  step 1 "启动本地网页预览"
  warn "这是只读 UI 预览，不会连接设备、拨号或发送短信"
  printf '打开：http://%s:%s/\n按 Ctrl-C 结束预览。\n' "$host" "$port"
  (cd "$ROOT_DIR/phone-gateway/rp" && exec "$PYTHON_BIN" -m http.server "$port" --bind "$host")
}

quickstart() {
  prepare
  init_runtime
  preview "$@"
}

production_check() {
  local file domain pbx device_auth cert key config_file strict=0 missing=0
  file="$(runtime_dir)/install.env"
  runtime_value() {
    [ -f "$file" ] || return 1
    sed -n "s/^$1=//p" "$file" | head -1
  }
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --strict) strict=1; shift ;;
      -h|--help) printf '用法：./install.sh production-check [--strict]\n'; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done
  step 1 "检查上线依赖"
  if [ -f "$file" ]; then
    ok "本地运行文件：$file"
  else
    warn "尚未生成本地运行文件：运行 ./install.sh init"
  fi
  for item in nginx asterisk openssl; do
    if command -v "$item" >/dev/null 2>&1; then ok "工具可用：$item"; else warn "缺少工具：$item"; missing=1; fi
  done
  domain="${RP_GATEWAY_DOMAIN:-$(runtime_value RP_GATEWAY_PUBLIC_ORIGIN || true)}"
  pbx="${RP_GATEWAY_PBX_ENDPOINT:-$(runtime_value RP_GATEWAY_PBX_ENDPOINT || true)}"
  device_auth="${RP_GATEWAY_DEVICE_AUTH_FILE:-$(runtime_value RP_GATEWAY_DEVICE_AUTH_FILE || true)}"
  config_file="${RP_GATEWAY_CONFIG_FILE:-$(runtime_value RP_GATEWAY_CONFIG_FILE || true)}"
  cert="$(runtime_value RP_GATEWAY_HTTPS_CERT || true)"
  key="$(runtime_value RP_GATEWAY_HTTPS_KEY || true)"
  if [ -n "$domain" ]; then ok "域名已提供"; else warn "未提供 HTTPS 域名"; missing=1; fi
  if [ -n "$cert" ] && [ -f "$cert" ] && [ -n "$key" ] && [ -f "$key" ]; then ok "HTTPS 证书和私钥可读"; else warn "未提供可读的 HTTPS 证书和私钥"; missing=1; fi
  if [ -n "$pbx" ]; then ok "PBX 地址已提供"; else warn "未提供 PBX/Asterisk 地址"; missing=1; fi
  if [ -n "$device_auth" ] && [ -f "$device_auth" ]; then ok "设备认证文件可读"; else warn "未提供可读的设备认证文件"; missing=1; fi
  if [ -n "$config_file" ] && [ -f "$config_file" ]; then ok "生产配置文件可读"; else warn "未提供可读的生产配置文件"; missing=1; fi
  cat <<'EOF'

这些项目是生产连接的实际依赖，不是本地预览的必填项：
  HTTPS 域名与证书：让浏览器安全访问并启用来电通知
  PBX/Asterisk：建立 SIP 信令与电话路由
  设备认证：让网关知道哪台 Android 设备可以接入
  数据库与密钥：保存会话、短信和加密状态
EOF
  if [ "$strict" -eq 1 ] && [ "$missing" -ne 0 ]; then
    warn "严格模式：生产条件不完整，返回非零；这不是上线成功"
    return 1
  fi
}

source_tree_sha256() {
  "$PYTHON_BIN" - "$1" <<'PY'
import hashlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
digest = hashlib.sha256()
for path in sorted(p for p in root.rglob('*') if p.is_file()):
    relative = path.relative_to(root).as_posix().encode()
    data = path.read_bytes()
    digest.update(len(relative).to_bytes(8, 'big'))
    digest.update(relative)
    digest.update(len(data).to_bytes(8, 'big'))
    digest.update(data)
print(digest.hexdigest())
PY
}

server_stage() {
  local prefix="$ROOT_DIR/.rp-gateway-stage"
  local force=0 source_sha256="${RP_GATEWAY_SOURCE_SHA256:-}"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --prefix) [ "$#" -ge 2 ] || die "--prefix 需要目录"; prefix="$2"; shift 2 ;;
      --source-sha256) [ "$#" -ge 2 ] || die "--source-sha256 需要 64 位十六进制摘要"; source_sha256="$2"; shift 2 ;;
      --force) force=1; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done

  if [ -n "$source_sha256" ]; then
    case "$source_sha256" in
      *[!0123456789abcdefABCDEF]*) die "--source-sha256 必须是 64 位十六进制摘要" ;;
    esac
    [ "${#source_sha256}" -eq 64 ] || die "--source-sha256 必须是 64 位十六进制摘要"
  fi

  case "$prefix" in
    /|/etc|/usr|/opt) die "拒绝使用过于宽泛的目录：$prefix" ;;
  esac
  if [ -e "$prefix" ] && [ "$force" -ne 1 ]; then
    die "$prefix 已存在；如确认覆盖，请追加 --force"
  fi

  step 1 "暂存已提交源码"
  mkdir -p "$(dirname -- "$prefix")"
  local tmp
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/rp-gateway-stage.XXXXXX")"
  trap 'rm -rf "$tmp"' RETURN
  local revision=working-tree source_origin=working-tree
  if command -v git >/dev/null 2>&1 && git -C "$ROOT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git -C "$ROOT_DIR" archive --format=tar HEAD | tar -x -C "$tmp"
    revision="$(git -C "$ROOT_DIR" rev-parse HEAD)"
    source_origin=git-archive
  else
    "$PYTHON_BIN" - "$ROOT_DIR" "$tmp" <<'PY'
import shutil
import sys
from pathlib import Path

src, dst = map(Path, sys.argv[1:])
ignored = shutil.ignore_patterns('.git', '.venv', '.rp-gateway-stage', '.rp-gateway-runtime', '__pycache__', '*.pyc')
for item in src.iterdir():
    if item.name in {'.git', '.venv', '.rp-gateway-stage', '.rp-gateway-runtime', '__pycache__'}:
        continue
    target = dst / item.name
    if item.is_dir():
        shutil.copytree(item, target, ignore=ignored, dirs_exist_ok=True)
    else:
        shutil.copy2(item, target)
PY
  fi
  local source_tree
  source_tree="$(source_tree_sha256 "$tmp")"
  if [ "$force" -eq 1 ]; then rm -rf "$prefix"; fi
  mv "$tmp" "$prefix"
  trap - RETURN
  install -d -m 700 "$prefix/runtime"
  printf 'commit=%s\nsource_origin=%s\nsource_sha256=%s\nsource_tree_sha256=%s\ninstalled_at=%s\n' \
    "$revision" "$source_origin" "${source_sha256:-not-provided}" "$source_tree" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
    > "$prefix/runtime/install-manifest"
  chmod 600 "$prefix/runtime/install-manifest"
  ok "源码已暂存到 $prefix"
  warn "未启用 systemd、未写入 Nginx/Asterisk、未创建或读取任何生产密钥"
}

android_preflight() {
  local module="$1" sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
  if ! command -v java >/dev/null 2>&1; then
    die "Android 构建需要 JDK；当前找不到 java。安装 JDK 17+ 后再重试。"
  fi
  if [ -z "$sdk" ] && [ -f "$module/local.properties" ]; then
    sdk="$(sed -n 's/^sdk.dir=//p' "$module/local.properties" | head -1)"
  fi
  if [ -z "$sdk" ]; then
    for candidate in "$HOME/Library/Android/sdk" "$HOME/Android/Sdk"; do
      if [ -d "$candidate" ]; then sdk="$candidate"; break; fi
    done
  fi
  [ -n "$sdk" ] && [ -d "$sdk" ] || die "Android 构建需要 Android SDK；请设置 ANDROID_HOME/ANDROID_SDK_ROOT，或在项目中提供 local.properties。"
  ok "Android 构建工具可用：JDK + SDK"
}

android_build() {
  local target=auto variant=debug
  if [ "${1:-}" = "sms" ] || [ "${1:-}" = "voice" ]; then
    target="$1"; shift
  fi
  variant="${1:-debug}"
  case "$variant" in debug|release) ;; *) die "构建类型只能是 debug 或 release" ;; esac
  if [ "$target" != sms ] && [ -x "$ROOT_DIR/device/gsm2sip/build.sh" ]; then
    android_preflight "$ROOT_DIR/device/gsm2sip"
    step 1 "构建语音网关（$variant）"
    (cd "$ROOT_DIR/device/gsm2sip" && SKIP_INSTALL=1 ./build.sh "$variant")
    ok "语音网关 APK 和 Magisk 模块已生成；未自动安装到任何设备"
    return 0
  fi
  if [ "$target" = voice ]; then die "找不到 device/gsm2sip/build.sh"; fi
  [ -x "$ROOT_DIR/device/android-sms-gateway/gradlew" ] || die "找不到 Android 构建脚本：device/android-sms-gateway/gradlew"
  android_preflight "$ROOT_DIR/device/android-sms-gateway"
  local task=assembleDebug
  [ "$variant" = release ] && task=assembleRelease
  step 1 "构建短信网关（$variant）"
  (cd "$ROOT_DIR/device/android-sms-gateway" && ./gradlew --no-daemon "$task")
  ok "短信网关 APK 已生成；未自动安装到任何设备"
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
    quickstart) quickstart "$@" ;;
    init) init_runtime "$@" ;;
    preview) preview "$@" ;;
    production-check|doctor) production_check "$@" ;;
    server) server_stage "$@" ;;
    android-build) android_build "$@" ;;
    test|tests) run_tests ;;
    *) die "未知命令：$command（使用 --help 查看）" ;;
  esac
}

main "$@"
