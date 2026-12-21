#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
git -C "$REPO_DIR" config core.hooksPath scripts/hooks
printf 'Installed git hooks from %s/scripts/hooks\n' "$REPO_DIR"
