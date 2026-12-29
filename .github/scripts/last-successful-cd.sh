#!/usr/bin/env bash
# 今のブランチで最後に成功した CD のコミットの SHA を出力する（なければ何も出力しない）
set -euo pipefail

gh api "repos/$GITHUB_REPOSITORY/actions/workflows/cd.yml/runs?branch=$GITHUB_REF_NAME&status=success&per_page=1" \
  --jq '.workflow_runs[0].head_sha // empty'
