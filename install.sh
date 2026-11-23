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
  ./install.sh                         打开交互式一键安装菜单（非交互时等同 prepare）
  ./install.sh menu                    打开交互式一键安装菜单
  ./install.sh install                 一键安装／更新（one-click 的直观别名）
  ./install.sh setup                   向导式填写域名、PBX 和设备清单
  ./install.sh summary                查看已保存配置摘要（隐藏敏感值）
  ./install.sh one-click [--yes]       自动准备依赖、初始化并运行配置向导
  ./install.sh system-deps [profile]   自动安装缺少的基础系统工具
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
  RP_GATEWAY_INSTALL_PREFIX=/opt/rp-gateway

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

install_system_dependencies() {
  local profile="" pbx_endpoint="" package_manager="" item command package auto_yes=0
  local -a specs=() missing=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --yes) auto_yes=1; shift ;;
      --profile) [ "$#" -ge 2 ] || die "--profile 需要 base、production 或 android"; profile="$2"; shift 2 ;;
      --pbx) [ "$#" -ge 2 ] || die "--pbx 需要 PBX 地址"; pbx_endpoint="$2"; shift 2 ;;
      -h|--help)
        printf '用法：./install.sh system-deps [base|production|android] [PBX] [--yes]\n'
        return 0
        ;;
      base|production|android)
        [ -n "$profile" ] || profile="$1"
        shift
        ;;
      *)
        [ -n "$pbx_endpoint" ] || pbx_endpoint="$1"
        shift
        ;;
    esac
  done
  profile="${profile:-base}"
  case "$profile" in
    base)
      specs=("curl:curl" "unzip:unzip" "zip:zip")
      ;;
    production)
      specs=("nginx:nginx" "openssl:openssl" "curl:curl" "unzip:unzip" "zip:zip")
      case "$pbx_endpoint" in
        sip://127.0.0.1*|sips://127.0.0.1*|ws://127.0.0.1*|wss://127.0.0.1*|sip://localhost*|sips://localhost*|ws://localhost*|wss://localhost*)
          specs+=("asterisk:asterisk")
          ;;
      esac
      ;;
    android)
      specs=("java:openjdk-17-jdk" "adb:android-tools-adb" "unzip:unzip" "zip:zip")
      ;;
    *) die "未知系统依赖配置：$profile（可用：base、production、android）" ;;
  esac
  if [ "$profile" != android ] && ! "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import venv
PY
  then
    if command -v apt-get >/dev/null 2>&1; then
      local python_version venv_package
      python_version="$($PYTHON_BIN -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
      venv_package="python${python_version}-venv"
      specs+=("python-venv:${venv_package}")
      warn "当前 Python 缺少 venv，将同时准备 $venv_package"
    else
      warn "当前 Python 缺少 venv；请安装对应的 Python venv 包后重试"
    fi
  fi
  for item in "${specs[@]}"; do
    command="${item%%:*}"
    package="${item#*:}"
    if command -v "$command" >/dev/null 2>&1; then
      ok "系统工具已存在：$command"
    else
      missing+=("$package")
    fi
  done
  [ "${#missing[@]}" -gt 0 ] || { ok "所需系统工具已经齐全"; return 0; }
  warn "缺少系统包：${missing[*]}"
  if command -v apt-get >/dev/null 2>&1; then
    package_manager=apt
  elif command -v brew >/dev/null 2>&1; then
    package_manager=brew
    warn "当前通过 Homebrew 安装；Asterisk、Android SDK 等系统组件仍需按目标平台单独处理。"
  else
    warn "未找到 apt-get 或 Homebrew，安装器无法自动补齐系统包。"
    return 1
  fi
  local install_now=0
  if [ "$auto_yes" -eq 1 ]; then
    install_now=1
  else
    prompt_yes_no install_now "是否自动安装缺少的系统包" y || return 1
  fi
  [ "$install_now" -eq 1 ] || { warn "已跳过系统包安装；后续检查会列出缺项。"; return 1; }
  if [ "$package_manager" = apt ]; then
    if [ "$(id -u)" -eq 0 ]; then
      apt-get update
      DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    elif command -v sudo >/dev/null 2>&1; then
      sudo apt-get update
      sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
      warn "当前用户没有 root 或 sudo，无法安装系统包。"
      return 1
    fi
  else
    brew install "${missing[@]}"
  fi
  ok "系统包安装完成"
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
RP_GATEWAY_DEVICE_INVENTORY=
RP_GATEWAY_INSTALL_PREFIX=/opt/rp-gateway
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

prompt_value() {
  local __name="$1" prompt="$2" default="${3:-}" input
  if [ -n "$default" ]; then
    printf '%s [%s]: ' "$prompt" "$default"
  else
    printf '%s: ' "$prompt"
  fi
  IFS= read -r input || return 1
  printf -v "$__name" '%s' "${input:-$default}"
}

prompt_required() {
  local __name="$1" prompt="$2" default="${3:-}" answer
  while :; do
    prompt_value answer "$prompt" "$default" || return 1
    if [ -n "$answer" ]; then
      printf -v "$__name" '%s' "$answer"
      return 0
    fi
    warn "此项不能为空。"
  done
}

prompt_yes_no() {
  local __name="$1" prompt="$2" default="${3:-y}" answer normalized
  while :; do
    if [ "$default" = y ]; then
      printf '%s [Y/n]: ' "$prompt"
    else
      printf '%s [y/N]: ' "$prompt"
    fi
    IFS= read -r answer || return 1
    normalized="${answer:-$default}"
    case "$normalized" in
      y|Y|yes|YES) printf -v "$__name" '%s' 1; return 0 ;;
      n|N|no|NO) printf -v "$__name" '%s' 0; return 0 ;;
      *) warn "请输入 y 或 n。" ;;
    esac
  done
}

runtime_read() {
  local key="$1" file="$(runtime_dir)/install.env"
  [ -f "$file" ] || return 0
  sed -n "s/^${key}=//p" "$file" | head -1
}

runtime_set() {
  local file="$(runtime_dir)/install.env"
  [ -f "$file" ] || die "尚未生成本地运行文件：运行 ./install.sh init"
  "$PYTHON_BIN" - "$file" "$@" <<'PY'
from pathlib import Path
import os
import sys
import tempfile

path = Path(sys.argv[1])
args = sys.argv[2:]
if len(args) % 2:
    raise SystemExit('runtime_set 参数必须成对出现')
updates = dict(zip(args[::2], args[1::2]))
for key, value in updates.items():
    if '\n' in value or '\r' in value:
        raise SystemExit(f'{key} 不能包含换行')
lines = path.read_text(encoding='utf-8').splitlines()
seen = set()
out = []
for line in lines:
    key = line.split('=', 1)[0] if '=' in line else ''
    if key in updates:
        out.append(f'{key}={updates[key]}')
        seen.add(key)
    else:
        out.append(line)
for key, value in updates.items():
    if key not in seen:
        out.append(f'{key}={value}')
content = '\n'.join(out) + '\n'
fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent, text=True)
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as temp:
        temp.write(content)
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)
finally:
    if os.path.exists(temp_name):
        os.unlink(temp_name)
PY
}

runtime_set_secret() {
  local file="$(runtime_dir)/install.env" key="$1" value
  [ -f "$file" ] || die "尚未生成本地运行文件：运行 ./install.sh init"
  value="$(cat)"
  "$PYTHON_BIN" - "$file" "$key" 3<<<"$value" <<'PY'
from pathlib import Path
import os
import sys
import tempfile

path = Path(sys.argv[1])
key = sys.argv[2]
value = os.fdopen(3, 'r', encoding='utf-8').read()
if value.endswith('\n'):
    value = value[:-1]
if '\n' in value or '\r' in value:
    raise SystemExit(f'{key} 不能包含换行')
lines = path.read_text(encoding='utf-8').splitlines()
out = []
seen = False
for line in lines:
    line_key = line.split('=', 1)[0] if '=' in line else ''
    if line_key == key:
        out.append(f'{key}={value}')
        seen = True
    else:
        out.append(line)
if not seen:
    out.append(f'{key}={value}')
content = '\n'.join(out) + '\n'
fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent, text=True)
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as temp:
        temp.write(content)
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)
finally:
    if os.path.exists(temp_name):
        os.unlink(temp_name)
PY
}

secure_prompt() {
  local __name="$1" prompt="$2" answer
  printf '%s: ' "$prompt"
  IFS= read -r -s answer || return 1
  printf '\n' >&2
  printf -v "$__name" '%s' "$answer"
}

discover_adb_devices() {
  command -v adb >/dev/null 2>&1 || return 0
  adb devices 2>/dev/null | awk '$2 == "device" { print $1 }'
}

write_device_inventory() {
  local inventory="$1" rows_file="$2"
  "$PYTHON_BIN" - "$inventory" "$rows_file" <<'PY'
import json
import os
import sys
from pathlib import Path

inventory, rows_file = map(Path, sys.argv[1:])
rows = []
for raw in rows_file.read_text(encoding='utf-8').splitlines():
    if not raw:
        continue
    name, serial = raw.split('\t', 1)
    rows.append({'display_name': name, 'serial': serial, 'enabled': True})
inventory.parent.mkdir(parents=True, exist_ok=True)
inventory.write_text(json.dumps({'version': 1, 'devices': rows}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
os.chmod(inventory, 0o600)
print(f'已保存 {len(rows)} 台设备的本地清单：{inventory}')
PY
}

configure_devices() {
  local inventory rows_file count i name serial default_count
  inventory="$(runtime_read RP_GATEWAY_DEVICE_INVENTORY)"
  [ -n "$inventory" ] || inventory="$(runtime_dir)/devices.json"
  rows_file="$(mktemp "${TMPDIR:-/tmp}/rp-gateway-devices.XXXXXX")"
  trap 'rm -f "$rows_file"' RETURN
  local -a detected=()
  while IFS= read -r serial; do
    [ -n "$serial" ] && detected+=("$serial")
  done < <(discover_adb_devices)
  default_count="${#detected[@]}"
  if [ "$default_count" -gt 0 ]; then
    ok "ADB 已发现 $default_count 台在线设备：${detected[*]}"
  else
    warn "未发现在线 ADB 设备；可以先录入显示名，序列号留空后再补。"
  fi
  prompt_value count "要配置几台设备（0-16）" "$default_count" || return 1
  case "$count" in ''|*[!0-9]*) die "设备数量必须是 0 到 16 的整数" ;; esac
  [ "$count" -le 16 ] || die "设备数量不能超过 16"
  : > "$rows_file"
  for ((i=0; i<count; i++)); do
    local default_name="设备$((i + 1))" default_serial="${detected[$i]:-}"
    prompt_required name "第 $((i + 1)) 台设备显示名" "$default_name" || return 1
    prompt_value serial "第 $((i + 1)) 台设备序列号（可留空）" "$default_serial" || return 1
    case "$name$serial" in *$'\n'*|*$'\r'*|*$'\t'*) die "设备名和序列号不能包含换行或制表符" ;; esac
    printf '%s\t%s\n' "$name" "$serial" >> "$rows_file"
  done
  write_device_inventory "$inventory" "$rows_file"
  runtime_set RP_GATEWAY_DEVICE_INVENTORY "$inventory"
  trap - RETURN
  rm -f "$rows_file"
}

setup_wizard() {
  local file="$(runtime_dir)/install.env" target origin cert key pbx pbx_user pbx_password auth config devices_yes mode prefix
  [ -f "$file" ] || init_runtime
  step 1 "选择安装目标"
  printf '  1) 本地预览：只准备环境和网页，不要求生产配置\n'
  printf '  2) 生产向导：填写 HTTPS、PBX、设备认证和设备清单\n'
  prompt_value target "请选择 1 或 2" "2" || return 1
  case "$target" in
    1)
      runtime_set RP_GATEWAY_MODE local
      ok "已选择本地预览模式；不会要求域名、PBX 或设备认证。"
      return 0
      ;;
    2) ;;
    *) die "请选择 1 或 2" ;;
  esac
  mode=production
  prefix="$(runtime_read RP_GATEWAY_INSTALL_PREFIX)"
  prompt_required prefix "源码暂存目录" "${prefix:-/opt/rp-gateway}" || return 1
  case "$prefix" in
    /|/etc|/usr|/opt) die "源码暂存目录不能使用过于宽泛的目录：$prefix" ;;
  esac
  while :; do
    prompt_required origin "公开 HTTPS 地址（例如 https://example.com）" "$(runtime_read RP_GATEWAY_PUBLIC_ORIGIN)" || return 1
    if [[ "$origin" =~ ^https://[^/]+/?$ ]]; then break; fi
    warn "HTTPS 地址必须是 https://host，不要带路径。"
  done
  local host="${origin#https://}"
  host="${host%%/*}"
  cert="$(runtime_read RP_GATEWAY_HTTPS_CERT)"
  key="$(runtime_read RP_GATEWAY_HTTPS_KEY)"
  [ -n "$cert" ] || [ ! -f "/etc/letsencrypt/live/$host/fullchain.pem" ] || cert="/etc/letsencrypt/live/$host/fullchain.pem"
  [ -n "$key" ] || [ ! -f "/etc/letsencrypt/live/$host/privkey.pem" ] || key="/etc/letsencrypt/live/$host/privkey.pem"
  prompt_value cert "HTTPS 证书路径（可留空，稍后补齐）" "$cert" || return 1
  prompt_value key "HTTPS 私钥路径（可留空，稍后补齐）" "$key" || return 1
  while :; do
    prompt_required pbx "PBX 地址（sip/sips/ws/wss）" "$(runtime_read RP_GATEWAY_PBX_ENDPOINT)" || return 1
    if [[ "$pbx" =~ ^(sip|sips|ws|wss)://[^[:space:]]+$ ]]; then break; fi
    warn "PBX 地址必须以 sip://、sips://、ws:// 或 wss:// 开头。"
  done
  prompt_value pbx_user "PBX 用户名（可留空，使用设备认证文件）" "$(runtime_read RP_GATEWAY_PBX_USERNAME)" || return 1
  if [ -n "$pbx_user" ]; then
    secure_prompt pbx_password "PBX 密码（不会回显）" || return 1
  else
    pbx_password="$(runtime_read RP_GATEWAY_PBX_PASSWORD)"
  fi
  prompt_value auth "设备认证文件路径" "$(runtime_read RP_GATEWAY_DEVICE_AUTH_FILE)" || return 1
  prompt_value config "生产配置文件路径" "$(runtime_read RP_GATEWAY_CONFIG_FILE)" || return 1
  prompt_yes_no devices_yes "现在配置设备显示名和序列号吗" y || return 1
  runtime_set RP_GATEWAY_MODE "$mode" RP_GATEWAY_INSTALL_PREFIX "$prefix" RP_GATEWAY_PUBLIC_ORIGIN "$origin" RP_GATEWAY_HTTPS_CERT "$cert" RP_GATEWAY_HTTPS_KEY "$key" RP_GATEWAY_PBX_ENDPOINT "$pbx" RP_GATEWAY_PBX_USERNAME "$pbx_user" RP_GATEWAY_DEVICE_AUTH_FILE "$auth" RP_GATEWAY_CONFIG_FILE "$config"
  printf '%s' "$pbx_password" | runtime_set_secret RP_GATEWAY_PBX_PASSWORD
  if [ "$devices_yes" -eq 1 ]; then configure_devices; else warn "已跳过设备清单；生产严格检查会把它列为缺项。"; fi
  ok "生产参数已写入权限为 600 的本地运行文件：$file"
  warn "这里只生成本地配置和清单，不会猜测设备认证、不创建证书，也不会自动启用 systemd。"
}

production_check() {
  local file domain pbx device_auth cert key config_file device_inventory mode strict=0 missing=0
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
    missing=1
  fi
  for item in nginx openssl; do
    if command -v "$item" >/dev/null 2>&1; then ok "工具可用：$item"; else warn "缺少工具：$item"; missing=1; fi
  done
  domain="${RP_GATEWAY_DOMAIN:-$(runtime_value RP_GATEWAY_PUBLIC_ORIGIN || true)}"
  pbx="${RP_GATEWAY_PBX_ENDPOINT:-$(runtime_value RP_GATEWAY_PBX_ENDPOINT || true)}"
  device_auth="${RP_GATEWAY_DEVICE_AUTH_FILE:-$(runtime_value RP_GATEWAY_DEVICE_AUTH_FILE || true)}"
  config_file="${RP_GATEWAY_CONFIG_FILE:-$(runtime_value RP_GATEWAY_CONFIG_FILE || true)}"
  device_inventory="${RP_GATEWAY_DEVICE_INVENTORY:-$(runtime_value RP_GATEWAY_DEVICE_INVENTORY || true)}"
  mode="$(runtime_value RP_GATEWAY_MODE || true)"
  cert="${RP_GATEWAY_HTTPS_CERT:-$(runtime_value RP_GATEWAY_HTTPS_CERT || true)}"
  key="${RP_GATEWAY_HTTPS_KEY:-$(runtime_value RP_GATEWAY_HTTPS_KEY || true)}"
  if [ "$mode" = production ]; then
    ok "已选择 production 模式"
  else
    warn "当前不是 production 模式；请运行 ./install.sh setup 完成生产向导"
    missing=1
  fi
  case "$pbx" in
    sip://127.0.0.1*|sips://127.0.0.1*|ws://127.0.0.1*|wss://127.0.0.1*|sip://localhost*|sips://localhost*|ws://localhost*|wss://localhost*)
      if command -v asterisk >/dev/null 2>&1; then ok "本机 Asterisk 可用"; else warn "PBX 指向本机，但缺少工具：asterisk"; missing=1; fi
      ;;
    '')
      warn "尚未提供 PBX 地址，暂不判断本机 Asterisk 是否需要"
      ;;
    *)
      ok "使用外部 PBX，不强制安装本机 Asterisk"
      ;;
  esac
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
  if [ "$mode" = production ]; then
    if [ -n "$device_inventory" ] && [ -f "$device_inventory" ] && [ -r "$device_inventory" ] && "$PYTHON_BIN" - "$device_inventory" <<'PY'
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding='utf-8'))
devices = data.get('devices')
if not isinstance(devices, list) or not devices:
    raise SystemExit(1)
for device in devices:
    if not isinstance(device, dict) or not device.get('display_name'):
        raise SystemExit(1)
PY
    then
      ok "设备清单可读且至少包含一台设备"
    else
      warn "生产模式缺少有效设备清单；请运行 ./install.sh setup"
      missing=1
    fi
  elif [ -n "$device_inventory" ]; then
    if [ -f "$device_inventory" ]; then ok "本地设备清单可读"; else warn "设备清单路径不存在：$device_inventory"; fi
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
      missing=1
    fi
  done
  cat <<'EOF'

这些项目是生产连接的实际依赖，不是本地预览的必填项：
  HTTPS 域名与证书：让浏览器安全访问并启用来电通知
  PBX/Asterisk：建立 SIP 信令与电话路由；使用外部 PBX 时不要求本机 Asterisk
  设备认证：让网关知道哪台 Android 设备可以接入
  数据库与密钥：保存会话、短信和加密状态
EOF
  if [ "$strict" -eq 1 ] && [ "$missing" -ne 0 ]; then
    warn "严格模式：生产条件不完整，返回非零；这不是上线成功"
    return 1
  fi
}

config_summary() {
  local file="$(runtime_dir)/install.env" key value
  printf '\nRP Gateway 当前配置摘要\n'
  if [ ! -f "$file" ]; then
    warn "尚未生成本地运行文件：运行 ./install.sh init"
    return 1
  fi
  printf '运行文件：%s\n' "$file"
  for key in RP_GATEWAY_MODE RP_GATEWAY_PUBLIC_ORIGIN RP_GATEWAY_INSTALL_PREFIX \
    RP_GATEWAY_PBX_ENDPOINT RP_GATEWAY_DEVICE_AUTH_FILE RP_GATEWAY_CONFIG_FILE \
    RP_GATEWAY_DEVICE_INVENTORY; do
    value="$(runtime_read "$key")"
    case "$key" in
      RP_GATEWAY_PBX_ENDPOINT|RP_GATEWAY_DEVICE_AUTH_FILE|RP_GATEWAY_CONFIG_FILE|RP_GATEWAY_DEVICE_INVENTORY)
        [ -n "$value" ] && printf '%s=%s\n' "$key" "$value" || printf '%s=(未填写)\n' "$key"
        ;;
      *) printf '%s=%s\n' "$key" "${value:-(未填写)}" ;;
    esac
  done
  printf '敏感值：已隐藏\n'
}

stage_with_privilege() {
  local prefix="/opt/rp-gateway" overwrite=0 parent auto_yes=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --yes) auto_yes=1; shift ;;
      --prefix) [ "$#" -ge 2 ] || die "--prefix 需要目录"; prefix="$2"; shift 2 ;;
      -h|--help) printf '用法：./install.sh stage [--prefix DIR] [--yes]\n'; return 0 ;;
      *) [ "$prefix" = /opt/rp-gateway ] || die "未知参数：$1"; prefix="$1"; shift ;;
    esac
  done
  parent="$(dirname -- "$prefix")"
  if [ -e "$prefix" ]; then
    if [ "$auto_yes" -eq 1 ]; then
      overwrite=1
    else
      prompt_yes_no overwrite "暂存目录已存在，是否覆盖 $prefix" n || return 1
    fi
    [ "$overwrite" -eq 1 ] || { warn "已取消覆盖"; return 0; }
  fi
  if [ -w "$parent" ] || [ -w "$prefix" ]; then
    if [ "$overwrite" -eq 1 ]; then server_stage --prefix "$prefix" --force; else server_stage --prefix "$prefix"; fi
  elif command -v sudo >/dev/null 2>&1 && { [ -t 0 ] || [ "$auto_yes" -eq 1 ]; }; then
    warn "需要管理员权限写入 $prefix；接下来由 sudo 负责权限提示。"
    if [ "$overwrite" -eq 1 ]; then sudo "$ROOT_DIR/install.sh" server --prefix "$prefix" --force; else sudo "$ROOT_DIR/install.sh" server --prefix "$prefix"; fi
  else
    warn "当前用户无权写入 $prefix；可改用 ./install.sh server --prefix ~/rp-gateway-stage"
    return 1
  fi
}

one_click() {
  local auto_yes=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --yes) auto_yes=1; shift ;;
      -h|--help) printf '用法：./install.sh install [--yes]\n'; return 0 ;;
      *) die "未知参数：$1" ;;
    esac
  done
  init_runtime
  setup_wizard
  if [ "$(runtime_read RP_GATEWAY_MODE)" = production ]; then
    if [ "$auto_yes" -eq 1 ]; then
      install_system_dependencies production "$(runtime_read RP_GATEWAY_PBX_ENDPOINT)" --yes
    else
      install_system_dependencies production "$(runtime_read RP_GATEWAY_PBX_ENDPOINT)"
    fi
    prepare
    local prefix="$(runtime_read RP_GATEWAY_INSTALL_PREFIX)"
    [ -n "$prefix" ] || prefix=/opt/rp-gateway
    if [ "$auto_yes" -eq 1 ]; then
      stage_with_privilege --prefix "$prefix" --yes
    else
      stage_with_privilege --prefix "$prefix"
    fi
    production_check --strict
    ok "一键安装完成：源码已暂存，严格生产检查通过"
  else
    prepare
    local preview_now=0
    prompt_yes_no preview_now "是否立即启动本地网页预览" y || return 1
    if [ "$preview_now" -eq 1 ]; then
      preview
    else
      ok "已完成本地安装；稍后可运行 ./install.sh preview"
    fi
  fi
}

menu() {
  while :; do
    printf '\nRP Gateway 一键安装菜单\n'
    printf '  1) 一键安装向导（依赖、配置、设备、检查）\n'
    printf '  2) 修改域名／PBX／设备清单\n'
    printf '  3) 自动安装缺少的系统依赖\n'
    printf '  4) 暂存服务端源码\n'
    printf '  5) 生产严格检查\n'
    printf '  6) Android 环境检查／构建\n'
    printf '  7) 运行核心测试\n'
    printf '  8) 启动本地网页预览\n'
    printf '  9) 查看当前配置摘要\n'
    printf '  0) 退出\n'
    local choice profile
    prompt_value choice "请选择" "1" || return 0
    case "$choice" in
      1) one_click || warn "本轮安装未完成，请根据上面的缺项修复后重试" ;;
      2) init_runtime; setup_wizard || warn "配置未完成" ;;
      3) profile="$(runtime_read RP_GATEWAY_MODE)"; [ "$profile" = production ] || profile=base; install_system_dependencies "$profile" "$(runtime_read RP_GATEWAY_PBX_ENDPOINT)" || warn "系统依赖未全部安装" ;;
      4) stage_with_privilege || warn "源码暂存未完成" ;;
      5) production_check --strict || warn "生产条件仍不完整" ;;
      6) if android_check; then prompt_yes_no build_android "是否继续构建 APK" n && [ "${build_android:-0}" -eq 1 ] && android_build; else warn "Android 环境不完整"; fi ;;
      7) run_tests || warn "测试未全部通过" ;;
      8) preview ;;
      9) config_summary ;;
      0) return 0 ;;
      *) warn "无效选项：$choice" ;;
    esac
  done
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
  if [ "$#" -gt 0 ]; then
    command="$1"; shift
  elif [ -t 0 ] && [ -t 1 ]; then
    command="menu"
  fi
  case "$command" in
    -h|--help|help) usage ;;
    check) check ;;
    prepare) prepare ;;
    quickstart) quickstart "$@" ;;
    menu) menu ;;
    setup|config) init_runtime; setup_wizard ;;
    summary) config_summary ;;
    one-click|install) one_click "$@" ;;
    init) init_runtime "$@" ;;
    preview) preview "$@" ;;
    production-check|doctor) production_check "$@" ;;
    system-deps) install_system_dependencies "$@" ;;
    android-check) android_check "$@" ;;
    server) server_stage "$@" ;;
    android-build) android_build "$@" ;;
    test|tests) run_tests ;;
    *) die "未知命令：$command（使用 --help 查看）" ;;
  esac
}

main "$@"
