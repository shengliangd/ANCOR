#!/usr/bin/env bash
# ANCOR standalone one-line installer.
#
# Installs ANCOR into its own isolated virtual environment (~/.ancor/venv) and
# exposes the `ancor` CLI at ~/.local/bin/ancor without touching other tools'
# configuration or environment.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/shengliangd/ANCOR-Hermes/dev/scripts/install.sh | bash
#   bash scripts/install.sh [--editable /path/to/repo] [--ref main] [--upgrade] [--uninstall] [--purge]
set -euo pipefail

REPO_URL="${ANCOR_REPO_URL:-https://github.com/shengliangd/ANCOR-Hermes.git}"
REF="${ANCOR_REF:-dev}"
ANCOR_HOME="${ANCOR_HOME:-$HOME/.ancor}"
BIN_DIR="${ANCOR_BIN_DIR:-$HOME/.local/bin}"
VENV_DIR="$ANCOR_HOME/venv"
SRC_DIR="$ANCOR_HOME/src"

EDITABLE_PATH=""
LOCAL_PATH=""
ACTION="install"
PURGE=0

usage() {
  cat <<EOF
ANCOR standalone installer (isolated venv at \$ANCOR_HOME/venv)

Options:
  --from <dir>       Install an isolated (non-editable) copy from a local ANCOR checkout
  --editable <dir>   Install in editable mode from a local ANCOR checkout
  --repo <url>       Git repository URL (default: $REPO_URL)
  --ref <branch|tag> Git branch or tag to install (default: $REF)
  --home <dir>       ANCOR home directory (default: $ANCOR_HOME)
  --bin-dir <dir>    Directory for the ancor symlink (default: $BIN_DIR)
  --upgrade          Update existing installation in place
  --uninstall        Remove ancor symlink, venv, and managed src (preserves DB/config)
  --purge            With --uninstall, also remove \$ANCOR_HOME (including DB/config)
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from) LOCAL_PATH="$2"; shift 2 ;;
    --editable) EDITABLE_PATH="$2"; shift 2 ;;
    --repo) REPO_URL="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --home) ANCOR_HOME="$2"; VENV_DIR="$ANCOR_HOME/venv"; SRC_DIR="$ANCOR_HOME/src"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --upgrade) ACTION="upgrade"; shift ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

log() { printf '[ancor-install] %s\n' "$*"; }

if [[ "$ACTION" == "uninstall" ]]; then
  rm -f "$BIN_DIR/ancor"
  rm -rf "$VENV_DIR" "$SRC_DIR"
  if [[ "$PURGE" -eq 1 ]]; then
    rm -rf "$ANCOR_HOME"
    log "Removed $BIN_DIR/ancor and purged $ANCOR_HOME."
  else
    log "Removed $BIN_DIR/ancor, $VENV_DIR, and $SRC_DIR (data in $ANCOR_HOME preserved)."
  fi
  exit 0
fi

mkdir -p "$ANCOR_HOME" "$BIN_DIR"

# 1. Resolve source directory
if [[ -n "$EDITABLE_PATH" ]]; then
  INSTALL_SRC="$(cd "$EDITABLE_PATH" && pwd)"
  log "Using local checkout (editable): $INSTALL_SRC"
elif [[ -n "$LOCAL_PATH" ]]; then
  INSTALL_SRC="$(cd "$LOCAL_PATH" && pwd)"
  log "Using local checkout (isolated copy): $INSTALL_SRC"
else
  if [[ -d "$SRC_DIR/.git" ]]; then
    log "Updating managed checkout in $SRC_DIR ($REF)..."
    git -C "$SRC_DIR" fetch --depth 1 origin "$REF"
    git -C "$SRC_DIR" checkout -q FETCH_HEAD
  else
    log "Cloning $REPO_URL ($REF) into $SRC_DIR..."
    git clone --depth 1 --branch "$REF" "$REPO_URL" "$SRC_DIR"
  fi
  INSTALL_SRC="$SRC_DIR"
fi

# 2. Create isolated virtual environment (reuse existing venv on upgrade so a running daemon on NAS is undisturbed)
if command -v uv >/dev/null 2>&1; then
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    log "Creating isolated venv with uv at $VENV_DIR..."
    uv venv --allow-existing --python ">=3.11" "$VENV_DIR" >/dev/null 2>&1 \
      || uv venv --allow-existing "$VENV_DIR"
  else
    log "Reusing existing venv at $VENV_DIR..."
  fi
  log "Installing ancor into $VENV_DIR..."
  if [[ -n "$EDITABLE_PATH" ]]; then
    uv pip install --python "$VENV_DIR/bin/python" --no-build-isolation -e "$INSTALL_SRC" 2>/dev/null \
      || uv pip install --python "$VENV_DIR/bin/python" -e "$INSTALL_SRC"
  else
    uv pip install --python "$VENV_DIR/bin/python" --reinstall-package ancor "$INSTALL_SRC"
  fi
else
  PYTHON_BIN="$(command -v python3 || true)"
  if [[ -z "$PYTHON_BIN" ]]; then
    echo "Error: Python 3.11+ or uv is required to install ANCOR." >&2
    exit 1
  fi
  "$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 11)' 2>/dev/null || {
    echo "Error: Python 3.11+ is required (found $("$PYTHON_BIN" --version 2>&1))." >&2
    exit 1
  }
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    log "Creating isolated venv with python3 -m venv at $VENV_DIR..."
    "$PYTHON_BIN" -m venv "$VENV_DIR"
  else
    log "Reusing existing venv at $VENV_DIR..."
  fi
  log "Installing ancor into $VENV_DIR..."
  "$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
  if [[ -n "$EDITABLE_PATH" ]]; then
    "$VENV_DIR/bin/pip" install -e "$INSTALL_SRC"
  else
    "$VENV_DIR/bin/pip" install --force-reinstall --no-deps "$INSTALL_SRC" \
      && "$VENV_DIR/bin/pip" install "$INSTALL_SRC"
  fi
fi

# 3. Expose single entrypoint symlink
ln -sfn "$VENV_DIR/bin/ancor" "$BIN_DIR/ancor"
log "Installed ancor -> $BIN_DIR/ancor (venv: $VENV_DIR)"

# 4. Smoke check
"$BIN_DIR/ancor" --help >/dev/null
log "Verification passed."

# 5. If an ANCOR daemon is already running, prompt whether to restart (default: No)
if "$BIN_DIR/ancor" daemon status 2>/dev/null \
    | "$VENV_DIR/bin/python" -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("running") else 1)' 2>/dev/null; then
  if (: </dev/tty >/dev/tty) 2>/dev/null; then
    reply=""
    printf '\n[ancor-install] An ANCOR daemon is currently running. Restart it now? [y/N] ' >/dev/tty
    IFS= read -r reply </dev/tty || reply=""
    reply="$(printf '%s' "$reply" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    case "$reply" in
      y|yes)
        log "Restarting ANCOR daemon..."
        "$BIN_DIR/ancor" daemon restart
        ;;
      *)
        log "Keeping existing ANCOR daemon running. Run 'ancor daemon restart' whenever you want to apply the update."
        ;;
    esac
  else
    log "An ANCOR daemon is currently running (non-interactive shell; not restarting). Run 'ancor daemon restart' when ready."
  fi
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    printf '\nNote: %s is not currently in your PATH. Add:\n  export PATH="%s:$PATH"\n' "$BIN_DIR" "$BIN_DIR"
    ;;
esac

cat <<EOF

ANCOR binary is installed in an isolated venv ($VENV_DIR).
Nothing was auto-configured and no external tool directories were modified.

Next steps:
  1. Run \`ancor doctor\` to inspect detected CLI backends (currently Codex).
  2. Configure ~/.ancor/config.yaml explicitly (or ask your AI coding agent to set it up
     for you based on \`ancor doctor\` output; you can also generate a commented template
     with \`ancor init\`).
  3. Optional: install the Interactor skill into a CLI via \`ancor install codex\`.
  4. Start services when ready: \`ancor daemon start\` and \`ancor web\`.
EOF
