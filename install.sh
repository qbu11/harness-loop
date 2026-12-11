#!/usr/bin/env bash
set -euo pipefail

# Zero-config installer for harness-loop across Antigravity, Claude Code, Codex, and future harnesses.
# Supports both remote `curl -fsSL ... | bash` and local `bash ./install.sh`.

REPO_URL="${HARNESS_LOOP_REPO_URL:-${AGY_LOOP_REPO_URL:-https://github.com/qbu11/harness-loop.git}}"
SKILL_NAME="harness-loop"
AGENTS_SKILLS_DIR="$HOME/.agents/skills"
CANONICAL_DIR="$AGENTS_SKILLS_DIR/$SKILL_NAME"
INIT_AGENTS_DIR=""
RUN_SETUP=0

usage() {
  cat <<'EOF'
Usage: install.sh [--setup] [--init-agents <repo_dir>] [--help]

Installs harness-loop into ~/.agents/skills/harness-loop, mounts symlinks for
Claude Code (~/.claude/skills), Codex (~/.codex/skills), Antigravity
(~/.gemini/config/skills), Antigravity CLI (~/.gemini/antigravity-cli/skills),
and ~/.local/bin/harness-loop, then runs `loopctl.py doctor`.

Options:
  --setup                   Run `loopctl.py setup --yes` (MCP, hooks, symlinks, CLI wrapper) before doctor
  --init-agents <repo_dir>  Also append the 3-line role template to <repo_dir>/AGENTS.md
  -h, --help                Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --setup)
      RUN_SETUP=1
      shift
      ;;
    --init-agents)
      if [ $# -lt 2 ]; then
        echo "ERROR: --init-agents requires a repository path argument" >&2
        exit 1
      fi
      INIT_AGENTS_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

PY_BIN="$(command -v python3 || true)"
if [ -z "$PY_BIN" ]; then
  echo "ERROR: python3 (>= 3.9) is required." >&2
  exit 1
fi
if ! "$PY_BIN" -B -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  echo "ERROR: python3 >= 3.9 is required (found $("$PY_BIN" --version 2>&1))." >&2
  exit 1
fi
if ! "$PY_BIN" -B -c 'import importlib.util, sys; sys.exit(0 if (importlib.util.find_spec("tomllib") or importlib.util.find_spec("tomli")) else 1)'; then
  echo "INFO: Python < 3.11 detected without 'tomli'. Core orchestration and setup wizard work with pure stdlib; optional Codex provider isolation/failover TOML parsing requires Python 3.11+ (stdlib tomllib) or 'pip install tomli'." >&2
fi

realpath_py() {
  "$PY_BIN" -B -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

SRC_ROOT=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  CAND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  if [ -f "$CAND_DIR/SKILL.md" ] && [ -f "$CAND_DIR/scripts/loopctl.py" ]; then
    SRC_ROOT="$CAND_DIR"
  fi
fi

mkdir -p "$AGENTS_SKILLS_DIR"
TS="$(date +%Y%m%d%H%M%S).$$.$(od -An -tx1 -N4 /dev/urandom 2>/dev/null | tr -d ' \n' || echo 0)"
LOCK_FILE="$AGENTS_SKILLS_DIR/.${SKILL_NAME}-install.lock"
LOCK_HELD=0
STAGING_DIR=""
BACKUP_DIR=""
CREATED_CANONICAL_DIR=0
INSTALL_SUCCESS=0
LINK_BACKUPS=()
CREATED_LINKS=()

acquire_install_lock() {
  exec 9>>"$LOCK_FILE"
  if "$PY_BIN" -B -c '
import fcntl, sys, time
deadline = time.monotonic() + 5.0
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.1)
'; then
    LOCK_HELD=1
    return 0
  fi
  exec 9>&-
  echo "ERROR: another harness-loop installation is currently in progress ($LOCK_FILE)." >&2
  return 1
}

release_install_lock() {
  if [ "$LOCK_HELD" -eq 1 ]; then
    exec 9>&-
    LOCK_HELD=0
  fi
}

cleanup_on_exit() {
  if [ -n "$STAGING_DIR" ] && { [ -e "$STAGING_DIR" ] || [ -L "$STAGING_DIR" ]; }; then
    "$PY_BIN" -B -c 'import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' "$STAGING_DIR" 2>/dev/null || true
    STAGING_DIR=""
  fi
  if [ "$INSTALL_SUCCESS" -eq 0 ]; then
    if [ "${#CREATED_LINKS[@]}" -gt 0 ]; then
      for created in "${CREATED_LINKS[@]}"; do
        if [ -L "$created" ]; then
          echo "WARN: removing newly created symlink $created" >&2
          "$PY_BIN" -B -c 'import os,sys; os.unlink(sys.argv[1])' "$created" 2>/dev/null || true
        fi
      done
    fi
    if [ "${#LINK_BACKUPS[@]}" -gt 0 ]; then
      for entry in "${LINK_BACKUPS[@]}"; do
        local orig="${entry%%|*}"
        local bak="${entry#*|}"
        if [ -e "$bak" ] || [ -L "$bak" ]; then
          echo "WARN: restoring symlink backup $bak -> $orig" >&2
          if [ -e "$orig" ] || [ -L "$orig" ]; then
            mv "$orig" "${orig}.failed.${TS}" 2>/dev/null || true
          fi
          mv "$bak" "$orig" 2>/dev/null || true
        fi
      done
    fi
    if [ -n "$BACKUP_DIR" ] && { [ -e "$BACKUP_DIR" ] || [ -L "$BACKUP_DIR" ]; }; then
      echo "WARN: installation failed; restoring backup $BACKUP_DIR -> $CANONICAL_DIR" >&2
      if [ -e "$CANONICAL_DIR" ] || [ -L "$CANONICAL_DIR" ]; then
        mv "$CANONICAL_DIR" "${CANONICAL_DIR}.failed.${TS}" 2>/dev/null || true
      fi
      mv "$BACKUP_DIR" "$CANONICAL_DIR" 2>/dev/null || true
    elif [ "$CREATED_CANONICAL_DIR" -eq 1 ] && [ -e "$CANONICAL_DIR" ]; then
      echo "WARN: installation failed; cleaning up partial install directory $CANONICAL_DIR" >&2
      "$PY_BIN" -B -c 'import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' "$CANONICAL_DIR" 2>/dev/null || true
    fi
  fi
  release_install_lock
}
trap cleanup_on_exit EXIT

acquire_install_lock

link_skill_dir() {
  local label="$1"
  local parent_dir="$2"
  mkdir -p "$parent_dir"
  local parent_real
  parent_real="$(realpath_py "$parent_dir")"
  if [ "$parent_real" = "$AGENTS_REAL" ]; then
    echo "  OK  $label: ALREADY_LINKED_VIA_PARENT ($parent_dir -> $parent_real)"
    return 0
  fi

  local had_existing=0
  local target="$parent_dir/$SKILL_NAME"
  if [ -L "$target" ] || [ -e "$target" ]; then
    local target_real
    target_real="$(realpath_py "$target")"
    if [ "$target_real" = "$CANON_REAL" ]; then
      echo "  OK  $label: $target -> $CANON_REAL"
      return 0
    fi
    local bak="${target}.bak.${TS}"
    echo "  WARN $label: backing up existing $target -> $bak"
    mv "$target" "$bak"
    LINK_BACKUPS+=("${target}|${bak}")
    had_existing=1
  fi

  ln -s "$CANONICAL_DIR" "$target"
  if [ "$had_existing" -eq 0 ]; then
    CREATED_LINKS+=("$target")
  fi
  echo "  OK  $label: linked $target -> $CANONICAL_DIR"
}

link_bin_wrapper() {
  local target_bin="$CANONICAL_DIR/bin/$SKILL_NAME"
  if [ ! -f "$target_bin" ]; then
    return 0
  fi
  chmod +x "$target_bin"
  local bin_dir="$HOME/.local/bin"
  local link_path="$bin_dir/$SKILL_NAME"
  mkdir -p "$bin_dir"

  local expected_real
  expected_real="$(realpath_py "$target_bin")"
  local had_existing=0
  if [ -L "$link_path" ] || [ -e "$link_path" ]; then
    local current_real
    current_real="$(realpath_py "$link_path")"
    if [ "$current_real" = "$expected_real" ]; then
      echo "  OK  CLI wrapper: $link_path -> $expected_real"
      return 0
    fi
    local bak="${link_path}.bak.${TS}"
    echo "  WARN CLI wrapper: backing up existing $link_path -> $bak"
    mv "$link_path" "$bak"
    LINK_BACKUPS+=("${link_path}|${bak}")
    had_existing=1
  fi

  ln -s "$target_bin" "$link_path"
  if [ "$had_existing" -eq 0 ]; then
    CREATED_LINKS+=("$link_path")
  fi
  echo "  OK  CLI wrapper: linked $link_path -> $target_bin"
}

mount_all_symlinks() {
  CANON_REAL="$(realpath_py "$CANONICAL_DIR")"
  AGENTS_REAL="$(realpath_py "$AGENTS_SKILLS_DIR")"
  echo ""
  echo "Mounting symlinks across harnesses..."
  link_skill_dir "Claude Code" "$HOME/.claude/skills"
  link_skill_dir "Codex" "$HOME/.codex/skills"
  link_skill_dir "Antigravity" "$HOME/.gemini/config/skills"
  link_skill_dir "Antigravity CLI" "$HOME/.gemini/antigravity-cli/skills"
}

if [ -z "$SRC_ROOT" ]; then
  if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git is required when installing from remote." >&2
    exit 1
  fi
  if [ -d "$CANONICAL_DIR/.git" ]; then
    # Invariant (#1): mount symlinks FIRST while existing git checkout is untouched!
    # If any symlink mount fails, rollback ONLY touches symlinks — never mutates or rewinds git refs/worktrees!
    mount_all_symlinks
    echo "Updating existing git checkout at $CANONICAL_DIR..."
    if [ -z "$(git -C "$CANONICAL_DIR" status --porcelain)" ]; then
      UPSTREAM_REF="$(git -C "$CANONICAL_DIR" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
      if [ -z "$UPSTREAM_REF" ]; then
        echo "WARN: current branch has no configured upstream tracking branch; skipping automatic git update." >&2
      else
        PREV_GIT_REF="$(git -C "$CANONICAL_DIR" symbolic-ref -q HEAD 2>/dev/null || true)"
        PREV_GIT_HEAD="$(git -C "$CANONICAL_DIR" rev-parse HEAD 2>/dev/null || true)"
        git -C "$CANONICAL_DIR" fetch --quiet
        CUR_REF_NOW="$(git -C "$CANONICAL_DIR" symbolic-ref -q HEAD 2>/dev/null || true)"
        CUR_HEAD_NOW="$(git -C "$CANONICAL_DIR" rev-parse HEAD 2>/dev/null || true)"
        FETCHED_HEAD="$(git -C "$CANONICAL_DIR" rev-parse --verify '@{u}^{commit}' 2>/dev/null || true)"
        if [ -n "$PREV_GIT_REF" ] && [ "$CUR_REF_NOW" = "$PREV_GIT_REF" ] && [ "$CUR_HEAD_NOW" = "$PREV_GIT_HEAD" ] && [ -n "$FETCHED_HEAD" ] && [ "$FETCHED_HEAD" != "$PREV_GIT_HEAD" ]; then
          git -C "$CANONICAL_DIR" merge --ff-only "$FETCHED_HEAD"
        elif [ "$CUR_REF_NOW" != "$PREV_GIT_REF" ] || [ "$CUR_HEAD_NOW" != "$PREV_GIT_HEAD" ]; then
          echo "WARN: checkout moved concurrently during fetch; preserving local git state." >&2
        fi
      fi
    else
      echo "WARN: $CANONICAL_DIR has local changes; skipping git update."
    fi
  else
    # Invariant (#2): clone into private per-PID staging dir; ONLY claim CREATED_CANONICAL_DIR after atomic mv succeeds!
    STAGING_DIR="$AGENTS_SKILLS_DIR/.${SKILL_NAME}.staging.$$.${TS}"
    echo "Cloning $REPO_URL -> $CANONICAL_DIR..."
    git clone "$REPO_URL" "$STAGING_DIR"
    if [ -e "$CANONICAL_DIR" ] || [ -L "$CANONICAL_DIR" ]; then
      local_bak="${CANONICAL_DIR}.bak.${TS}"
      echo "Backing up existing $CANONICAL_DIR -> $local_bak"
      mv "$CANONICAL_DIR" "$local_bak"
      BACKUP_DIR="$local_bak"
    fi
    mv "$STAGING_DIR" "$CANONICAL_DIR"
    STAGING_DIR=""
    if [ -z "$BACKUP_DIR" ]; then
      CREATED_CANONICAL_DIR=1
    fi
    mount_all_symlinks
  fi
else
  if ! command -v tar >/dev/null 2>&1; then
    echo "ERROR: tar is required for local directory installation." >&2
    exit 1
  fi
  REAL_SRC="$(realpath_py "$SRC_ROOT")"
  AGENTS_REAL="$(realpath_py "$AGENTS_SKILLS_DIR")"
  TARGET_CANON="$AGENTS_REAL/$SKILL_NAME"
  if [ "$REAL_SRC" = "$TARGET_CANON" ]; then
    echo "Already at canonical skill location: $CANONICAL_DIR"
  else
    # Invariant (#2): extract into private per-PID staging dir; ONLY claim CREATED_CANONICAL_DIR after atomic mv succeeds!
    STAGING_DIR="$AGENTS_SKILLS_DIR/.${SKILL_NAME}.staging.$$.${TS}"
    mkdir -p "$STAGING_DIR"
    tar --exclude='.git' --exclude='.agent-loop' --exclude='__pycache__' -C "$SRC_ROOT" -cf - . | tar -C "$STAGING_DIR" -xf -
    if [ -e "$CANONICAL_DIR" ] || [ -L "$CANONICAL_DIR" ]; then
      local_bak="${CANONICAL_DIR}.bak.${TS}"
      echo "Backing up existing $CANONICAL_DIR -> $local_bak"
      mv "$CANONICAL_DIR" "$local_bak"
      BACKUP_DIR="$local_bak"
    fi
    mv "$STAGING_DIR" "$CANONICAL_DIR"
    STAGING_DIR=""
    if [ -z "$BACKUP_DIR" ]; then
      CREATED_CANONICAL_DIR=1
    fi
    echo "Installed local copy -> $CANONICAL_DIR"
  fi
  mount_all_symlinks
fi

chmod +x \
  "$CANONICAL_DIR/install.sh" \
  "$CANONICAL_DIR/scripts/loopctl.py" \
  "$CANONICAL_DIR/scripts/audit_commits.py" \
  "$CANONICAL_DIR/scripts/test_loopctl.py" 2>/dev/null || true

if [ -f "$CANONICAL_DIR/bin/$SKILL_NAME" ]; then
  chmod +x "$CANONICAL_DIR/bin/$SKILL_NAME"
  link_bin_wrapper
fi

# Mark installation succeeded only after copy/clone/update AND all symlink mounts succeed
INSTALL_SUCCESS=1
release_install_lock

if [ "$RUN_SETUP" -eq 1 ]; then
  echo ""
  echo "Running host onboarding setup (MCP, hooks, symlinks, CLI wrapper)..."
  "$PY_BIN" -B "$CANONICAL_DIR/scripts/loopctl.py" setup --yes
fi

if [ -n "$INIT_AGENTS_DIR" ]; then
  echo ""
  echo "Appending AGENTS.md 3-line harness role snippet -> $INIT_AGENTS_DIR"
  "$PY_BIN" -B "$CANONICAL_DIR/scripts/loopctl.py" snippet --append "$INIT_AGENTS_DIR"
fi

echo ""
"$PY_BIN" -B "$CANONICAL_DIR/scripts/loopctl.py" doctor
