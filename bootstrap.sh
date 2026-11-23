#!/usr/bin/env bash
set -Eeuo pipefail

# 从 GitHub 获取源码后转交给仓库内的安装器。这个文件不保存凭据，也不猜测生产配置。
REPO_URL="${RP_GATEWAY_REPO_URL:-https://github.com/YuFengyfca/rp-gateway.git}"
REF="${RP_GATEWAY_REF:-main}"
TARGET="${RP_GATEWAY_DIR:-$PWD/rp-gateway}"
UPDATE=0
INSTALL_ARGS=()

die() { printf '错误：%s\n' "$*" >&2; exit 1; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dir)
      [ "$#" -ge 2 ] || die '--dir 需要目录'
      TARGET="$2"
      shift 2
      ;;
    --ref)
      [ "$#" -ge 2 ] || die '--ref 需要分支或标签'
      REF="$2"
      shift 2
      ;;
    --update)
      UPDATE=1
      shift
      ;;
    --yes)
      INSTALL_ARGS+=(--yes)
      shift
      ;;
    -h|--help)
      cat <<'EOF'
RP Gateway GitHub 安装入口

用法：
  ./bootstrap.sh                    下载 main 并启动一键向导
  ./bootstrap.sh --dir DIR          指定源码目录
  ./bootstrap.sh --ref REF          使用分支或标签
  ./bootstrap.sh --update            更新已有源码目录
  ./bootstrap.sh --yes               将 --yes 传给安装向导

环境变量：
  RP_GATEWAY_REPO_URL  Git 仓库地址
  RP_GATEWAY_REF       默认分支或标签
  RP_GATEWAY_DIR       默认安装目录

私有仓库需要先让 Git 使用已有的凭据助手、SSH key 或 GitHub CLI 登录状态。
脚本不会读取、保存或在终端输出访问令牌。
EOF
      exit 0
      ;;
    --)
      shift
      INSTALL_ARGS+=("$@")
      break
      ;;
    *)
      INSTALL_ARGS+=("$1")
      shift
      ;;
  esac
done

command -v git >/dev/null 2>&1 || die '需要 Git。请先安装 Git，再重新运行。'

if [ -e "$TARGET" ]; then
  if [ "$UPDATE" -ne 1 ]; then
    die "目标目录已存在：$TARGET；如需更新请追加 --update。"
  fi
  git -C "$TARGET" rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "目标目录不是 Git 仓库：$TARGET"
  git -C "$TARGET" fetch --depth 1 origin "$REF"
  git -C "$TARGET" checkout --detach "FETCH_HEAD"
else
  mkdir -p "$(dirname -- "$TARGET")"
  GIT_TERMINAL_PROMPT=0 git clone --depth 1 --branch "$REF" "$REPO_URL" "$TARGET" || {
    die '源码下载失败。私有仓库请先配置 Git 凭据助手、SSH key 或 GitHub CLI 登录状态。'
  }
fi

chmod +x "$TARGET/install.sh"
exec "$TARGET/install.sh" install "${INSTALL_ARGS[@]}"
