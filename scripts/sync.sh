#!/bin/bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_DIR="$HOME/dev/forks/csound-plugins.github.io"
FILES=(getrisset.sh getrisset.ps1)

for file in "${FILES[@]}"; do
    cp "$REPO_DIR/$file" "$SITE_DIR/docs"
done

CHANGED=false
for file in "${FILES[@]}"; do
    path="docs/$file"
    if ! git -C "$SITE_DIR" diff --quiet -- "$path" \
        || [ -n "$(git -C "$SITE_DIR" ls-files --others --exclude-standard -- "$path")" ]; then
        CHANGED=true
    fi
done

if [ "$CHANGED" != true ]; then
    echo "sync: installer scripts already up to date" >&2
    exit 0
fi

git -C "$SITE_DIR" add -- "${FILES[@]/#/docs/}"
git -C "$SITE_DIR" commit -m "Update risset installer" -- "${FILES[@]/#/docs/}"
git -C "$SITE_DIR" push
