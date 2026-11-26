#!/usr/bin/env bash
# Install the family-calendar git hooks.  Idempotent; safe to re-run after a
# clone.  Ported from pondycrane/LMAO's tools/install_hooks.sh (no bazel).
#
# Points core.hooksPath at the versioned .githooks/ directory and, when
# gitleaks is not already available, fetches the pinned release binary (MIT)
# into ~/.local/share/family-calendar/bin.  Nothing is copied into the repo.
#
#   bash tools/install_hooks.sh
#
# Until this runs, the secret gate is NOT active for your clone.
set -euo pipefail

GITLEAKS_VERSION="8.30.1"

ROOT=$(git rev-parse --show-toplevel) || {
    echo "install_hooks: run from inside the family-calendar clone" >&2
    exit 1
}
cd "$ROOT"

TMP_DIR=""
trap 'rm -rf "${TMP_DIR:-}"' EXIT

HOOKS_DIR=$(git rev-parse --git-path hooks)
mkdir -p "$HOOKS_DIR"
git config core.hooksPath .githooks
echo "install_hooks: core.hooksPath -> .githooks (pre-commit secret gate active)"

BIN_DIR="${FC_BIN_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/family-calendar/bin}"

die() {
    echo "install_hooks: $*" >&2
    exit 1
}

version_ok() {
    local bin=$1 v major rest minor
    v=$("$bin" version 2>/dev/null | head -n 1 | tr -d 'v') || return 1
    case "$v" in
        [0-9]*.[0-9]*) ;;
        *) return 1 ;;
    esac
    major=${v%%.*}
    rest=${v#*.}
    minor=${rest%%.*}
    [ "$major" -gt 8 ] || { [ "$major" -eq 8 ] && [ "$minor" -ge 19 ]; }
}

fetch() {
    local url=$1 out=$2
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$out" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$out" "$url"
    else
        die "curl or wget is required to download gitleaks"
    fi
}

have_engine() {
    if [ -n "${FC_GITLEAKS:-}" ] && [ -x "${FC_GITLEAKS:-}" ]; then
        echo "$FC_GITLEAKS"
        return 0
    fi
    if command -v gitleaks >/dev/null 2>&1; then
        command -v gitleaks
        return 0
    fi
    if [ -x "${XDG_DATA_HOME:-$HOME/.local/share}/lmao/bin/gitleaks" ]; then
        echo "${XDG_DATA_HOME:-$HOME/.local/share}/lmao/bin/gitleaks"
        return 0
    fi
    if [ -x "$BIN_DIR/gitleaks" ] && version_ok "$BIN_DIR/gitleaks"; then
        echo "$BIN_DIR/gitleaks"
        return 0
    fi
    return 1
}

if engine=$(have_engine) && version_ok "$engine"; then
    echo "install_hooks: gitleaks already available at $engine"
    exit 0
fi

# No usable engine: fetch the pinned release into the user's data dir.
mkdir -p "$BIN_DIR"
case "$(uname -s)" in
    Linux) os="linux" ;;
    Darwin) os="darwin" ;;
    *) die "unsupported OS $(uname -s); install gitleaks manually and set FC_GITLEAKS" ;;
esac
case "$(uname -m)" in
    x86_64|amd64) arch="x64" ;;
    aarch64|arm64) arch="arm64" ;;
    armv7*|armv6*) arch="arm" ;;
    *) die "unsupported arch $(uname -m); install gitleaks manually and set FC_GITLEAKS" ;;
esac

TMP_DIR=$(mktemp -d)
tarball="$TMP_DIR/gitleaks.tar.gz"
fetch "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_${os}_${arch}.tar.gz" "$tarball"
tar -xzf "$tarball" -C "$TMP_DIR" gitleaks
install -m 755 "$TMP_DIR/gitleaks" "$BIN_DIR/gitleaks"
echo "install_hooks: gitleaks ${GITLEAKS_VERSION} installed to $BIN_DIR/gitleaks"
