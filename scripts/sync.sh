#!/bin/bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_DIR="$HOME/dev/forks/csound-plugins.github.io"

cp "$REPO_DIR/getrisset.sh" "$SITE_DIR/docs"

if git -C "$SITE_DIR" diff --quiet -- docs/getrisset.sh \
    && [ -z "$(git -C "$SITE_DIR" ls-files --others --exclude-standard -- docs/getrisset.sh)" ]; then
    echo "sync: docs/getrisset.sh already up to date" >&2
    exit 0
fi

git -C "$SITE_DIR" add -- docs/getrisset.sh
git -C "$SITE_DIR" commit -m "Update risset installer" -- docs/getrisset.sh
git -C "$SITE_DIR" push
