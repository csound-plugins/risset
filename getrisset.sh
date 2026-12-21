#!/usr/bin/env bash
set -euo pipefail

# ═══════════════════════════════════════════════════════════════════
# risset installer
#
# One-line usage:
#   curl -fsSL https://csound-plugins.github.io/getrisset.sh | bash
#
# Installs uv if it is not already available, then installs risset with
# `uv tool install risset`. Pass --verbose for diagnostic output or --quiet
# to suppress all output unless an error occurs.
# ═══════════════════════════════════════════════════════════════════

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info()  { ((QUIET)) || printf "${BLUE}ℹ %s${NC}\n" "$*"; }
ok()    { ((QUIET)) || printf "${GREEN}✔ %s${NC}\n" "$*"; }
warn()  { ((QUIET)) || printf "${YELLOW}⚠ %s${NC}\n" "$*"; }
error() { printf "${RED}✖ %s${NC}\n" "$*" >&2; }

verbose() {
    if ((VERBOSE)); then
        printf '[verbose] %s\n' "$*"
    fi
}

VERBOSE=0
QUIET=0
while (($#)); do
    case "$1" in
        --verbose|-v)
            VERBOSE=1
            ;;
        --quiet)
            QUIET=1
            ;;
        *)
            error "Unknown option: $1"
            printf 'Usage: %s [--verbose] [--quiet]\n' "$0" >&2
            exit 1
            ;;
    esac
    shift
done

if ((VERBOSE)) && ((QUIET)); then
    error "Options --verbose and --quiet are mutually exclusive."
    exit 1
fi

require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        error "'$1' is required but not installed."
        exit 1
    fi
}

# resolve_uv
#
# Print the path to an existing uv executable, checking PATH first and then
# the standard uv installation locations. Returns 1 when uv is not found.
resolve_uv() {
    local candidate
    if candidate=$(command -v uv 2>/dev/null) && [ -n "$candidate" ]; then
        printf '%s' "$candidate"
        return 0
    fi

    local -a candidates=()
    if [ -n "${UV_INSTALL_DIR:-}" ]; then
        candidates+=("${UV_INSTALL_DIR}/uv")
    fi
    if [ -n "${XDG_BIN_HOME:-}" ]; then
        candidates+=("${XDG_BIN_HOME}/uv")
    fi
    if [ -n "${XDG_DATA_HOME:-}" ]; then
        candidates+=("${XDG_DATA_HOME}/../bin/uv")
    fi
    if [ -n "${HOME:-}" ]; then
        candidates+=("${HOME}/.local/bin/uv" "${HOME}/.cargo/bin/uv")
    fi

    for candidate in "${candidates[@]}"; do
        if [ -x "$candidate" ]; then
            printf '%s' "$candidate"
            return 0
        fi
    done
    return 1
}

# resolve_tool_bin_dir UV
#
# Print the directory where uv installs tool executables.
resolve_tool_bin_dir() {
    local uv=$1 dir
    if dir=$("$uv" tool dir --bin 2>/dev/null) && [ -n "$dir" ]; then
        printf '%s' "$dir"
    elif [ -n "${UV_TOOL_BIN_DIR:-}" ]; then
        printf '%s' "$UV_TOOL_BIN_DIR"
    else
        printf '%s' "${HOME:-}/.local/bin"
    fi
}

# ─── Detect operating system ───────────────────────────────────────
OS=$(uname -s)
case "$OS" in
    Linux|Darwin)
        ;;
    *)
        error "Unsupported operating system: $OS. Only Linux and macOS are supported."
        exit 1
        ;;
esac
verbose "Operating system: $OS"

# ─── Ensure uv is installed ────────────────────────────────────────
UV=$(resolve_uv || true)
if [ -z "$UV" ]; then
    require_command curl
    require_command sh
    info "uv not found. Installing uv..."
    verbose "Downloading installer from https://astral.sh/uv/install.sh"
    if ((QUIET)); then
        if ! { curl -LsSf https://astral.sh/uv/install.sh | sh -s -- --quiet; } >/dev/null 2>&1; then
            error "Failed to install uv."
            exit 1
        fi
    elif ((VERBOSE)); then
        curl -LsSf https://astral.sh/uv/install.sh | sh -s -- --verbose
    else
        curl -LsSf https://astral.sh/uv/install.sh | sh
    fi

    UV=$(resolve_uv || true)
    if [ -z "$UV" ]; then
        error "uv was installed but could not be located."
        error "Add the uv install directory to PATH and try again."
        exit 1
    fi
    ok "uv installed."
else
    verbose "Using uv at $UV"
fi
verbose "uv version: $("$UV" --version 2>/dev/null || echo unknown)"

# ─── Install risset ────────────────────────────────────────────────
info "Installing risset..."
verbose "Running: $UV tool install risset"
if ((QUIET)); then
    if ! "$UV" tool install risset >/dev/null 2>&1; then
        error "Failed to install risset."
        exit 1
    fi
elif ! "$UV" tool install risset; then
    error "Failed to install risset."
    exit 1
fi

TOOL_BIN_DIR=$(resolve_tool_bin_dir "$UV")
RISSET_BIN="${TOOL_BIN_DIR}/risset"
verbose "uv tool bin directory: $TOOL_BIN_DIR"
if [ -x "$RISSET_BIN" ]; then
    verbose "risset executable: $RISSET_BIN"
    verbose "risset version: $("$RISSET_BIN" --version 2>/dev/null || echo unknown)"
fi

if [ -x "$RISSET_BIN" ] && ! command -v risset >/dev/null 2>&1; then
    warn "$TOOL_BIN_DIR is not on your PATH."
    info "Open a new terminal, or add $TOOL_BIN_DIR to PATH, to run risset."
fi

if ((QUIET == 0)); then
    ok "risset installed."
    printf '\n'
    printf 'To update risset later, run:\n\n'
    printf '    uv tool upgrade risset\n\n'
fi
