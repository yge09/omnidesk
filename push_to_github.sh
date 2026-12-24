#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "用法: ./push_to_github.sh <你的GitHub仓库地址>"
  echo "示例: ./push_to_github.sh https://github.com/yourname/omnidesk.git"
  echo "  或: ./push_to_github.sh git@github.com:yourname/omnidesk.git"
  exit 1
fi

REPO_URL="$1"
git init -b main
git add .
git commit -m "feat: initial OmniDesk v2 (WebRTC, file transfer, UU-style multi-platform clients)"
git remote remove origin 2>/dev/null || true
git remote add origin "$REPO_URL"
git push -u origin main
echo "推送完成: $REPO_URL"
