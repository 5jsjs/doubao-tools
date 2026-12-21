#!/usr/bin/env bash
# 每天跑一遍：链接 → md → 推到 GitHub Pages 仓库
# 用法：GITHUB_TOKEN=ghp_xxx ./daily.sh
set -euo pipefail
cd "$(dirname "$0")"

REPO="${REPO:-5jsjs/my-aipages}"       # owner/name
BRANCH="${BRANCH:-main}"
SOURCE="${SOURCE:-./_posts}"           # 本地 md 目录
DEST="${DEST:-_posts}"                 # 仓库内目录
LINKS="${LINKS:-./links.txt}"

python3 doubao2md.py "$LINKS" --out "$SOURCE"
python3 ghsync.py --repo "$REPO" --branch "$BRANCH" --source "$SOURCE" --dest "$DEST"
