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
  ./install.sh android-check [--strict] [--install-ready]
                                       分别检查 JDK、Android SDK 和 ADB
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
  local compose_file="$ROOT_DIR/phone-gateway/private-server-compose.yml"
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
  cert="${RP_GATEWAY_HTTPS_CERT:-$(runtime_value RP_GATEWAY_HTTPS_CERT || true)}"
  key="${RP_GATEWAY_HTTPS_KEY:-$(runtime_value RP_GATEWAY_HTTPS_KEY || true)}"
  if [[ "$domain" =~ ^https://[^/]+/?$ ]]; then
    ok "HTTPS 域名已提供"
  else
    warn "HTTPS 域名必须是 https://host（当前为空或格式不正确）"
    missing=1
  fi
  if [ -n "$cert" ] && [ -f "$cert" ] && [ -r "$cert" ] && [ -n "$key" ] && [ -f "$key" ] && [ -r "$key" ]; then
    ok "HTTPS 证书和私钥可读"
    if [ "$(stat -c '%a' "$key" 2>/dev/null || stat -f '%Lp' "$key" 2>/dev/null || printf 600)" -gt 600 ] 2>/dev/null; then
      warn "HTTPS 私钥权限过宽（建议 600 或更严格）：$key"
      missing=1
    fi
  else
    warn "未提供可读的 HTTPS 证书和私钥"
    missing=1
  fi
  if [[ "$pbx" =~ ^(sip|sips|ws|wss)://[^[:space:]]+$ ]]; then
    ok "PBX 地址已提供"
  else
    warn "PBX 地址必须包含 sip://、sips://、ws:// 或 wss:// 协议"
    missing=1
  fi
  if [ -n "$device_auth" ] && [ -f "$device_auth" ] && [ -r "$device_auth" ]; then
    ok "设备认证文件可读"
    if [ "$(stat -c '%a' "$device_auth" 2>/dev/null || stat -f '%Lp' "$device_auth" 2>/dev/null || printf 600)" -gt 600 ] 2>/dev/null; then
      warn "设备认证文件权限过宽（建议 600 或更严格）：$device_auth"
      missing=1
    fi
  else
    warn "未提供可读的设备认证文件"
    missing=1
  fi
  if [ -n "$config_file" ] && [ -f "$config_file" ] && [ -r "$config_file" ]; then
    ok "生产配置文件可读"
  else
    warn "未提供可读的生产配置文件"
    missing=1
  fi
  if [ -f "$compose_file" ]; then
    if command -v docker >/dev/null 2>&1; then
      ok "Docker 可用（检测到私有数据库 Compose 模板）"
      if docker compose version >/dev/null 2>&1; then
        ok "Docker Compose 可用"
      else
        warn "检测到 Compose 模板，但 docker compose 不可用"
      fi
    else
      warn "检测到私有数据库 Compose 模板，但未找到 Docker；这不影响外部数据库部署"
    fi
  fi
  for template in "$ROOT_DIR/phone-gateway/sms-dashboard.service" "$ROOT_DIR/phone-gateway/rp/nginx-rp.conf"; do
    if [ -f "$template" ] && grep -Eq '/opt/smsgate-private|works\\.caufo\\.me' "$template"; then
      warn "部署模板仍含历史示例路径或域名，启用前必须替换：$template"
    fi
  done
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

android_sdk_path() {
  local module="${1:-}" sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
  if [ -z "$sdk" ] && [ -n "$module" ] && [ -f "$module/local.properties" ]; then
    sdk="$(sed -n 's/^sdk.dir=//p' "$module/local.properties" | head -1)"
  fi
  if [ -z "$sdk" ]; then
    for candidate in "$HOME/Library/Android/sdk" "$HOME/Android/Sdk" "$HOME/android-sdk" "/opt/android-sdk"; do
      if [ -d "$candidate" ]; then sdk="$candidate"; break; fi
    done
  fi
  printf '%s\n' "$sdk"
}

android_java_major() {
  command -v java >/dev/null 2>&1 || return 1
  java -version 2>&1 | sed -n 's/.*version "\([0-9][0-9]*\).*/\1/p' | head -1
}

android_check() {
  local strict=0 install_ready=0 missing=0 sdk module java_major
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --strict) strict=1; shift ;;
      --install-ready) install_ready=1; shift ;;
      -h|--help) printf '用法：./install.sh android-check [--strict] [--install-ready]\n'; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done
  step 1 "检查 Android 构建和安装条件"
  if command -v java >/dev/null 2>&1; then
    java_major="$(android_java_major || true)"
    if [ -n "$java_major" ] && [ "$java_major" -ge 17 ] 2>/dev/null; then
      ok "JDK 可用（Java ${java_major}）"
    else
      warn "需要 JDK 17+；当前 Java 版本无法确认或版本过低"
      missing=1
    fi
  else
    warn "缺少 JDK：找不到 java"
    missing=1
  fi
  module="$ROOT_DIR/device/gsm2sip"
  [ -d "$module" ] || module="$ROOT_DIR/device/android-sms-gateway"
  sdk="$(android_sdk_path "$module")"
  if [ -n "$sdk" ] && [ -d "$sdk" ]; then
    ok "Android SDK 可用：$sdk"
    if [ -d "$sdk/platforms" ] && [ -d "$sdk/build-tools" ]; then
      ok "SDK platforms/build-tools 目录可用"
    else
      warn "SDK 缺少 platforms 或 build-tools；Gradle 可能仍会失败"
      missing=1
    fi
  else
    warn "缺少 Android SDK：请设置 ANDROID_HOME/ANDROID_SDK_ROOT，或在模块 local.properties 指定 sdk.dir"
    missing=1
  fi
  if command -v adb >/dev/null 2>&1; then
    ok "ADB 可用（安装到实体设备时需要）"
  elif [ "$install_ready" -eq 1 ]; then
    warn "缺少 ADB；--install-ready 要求可安装到实体设备"
    missing=1
  else
    warn "未找到 ADB（不影响仅构建 APK；安装到设备前需要）"
  fi
  if [ "$strict" -eq 1 ] && [ "$missing" -ne 0 ]; then
    warn "严格模式：Android 条件不完整，返回非零"
    return 1
  fi
}

android_preflight() {
  local module="$1" sdk
  android_check --strict
  sdk="$(android_sdk_path "$module")"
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
    android-check) android_check "$@" ;;
    server) server_stage "$@" ;;
    android-build) android_build "$@" ;;
    test|tests) run_tests ;;
    *) die "未知命令：$command（使用 --help 查看）" ;;
  esac
}

main "$@"
