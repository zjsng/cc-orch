#!/usr/bin/env bash
# Install cc-orch (built from source, or the prebuilt binary in a release tarball) and the claude-orchestrator Agent Skill. Never edits your rules files.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: ./install.sh [options]
  --prefix DIR       install the binary as DIR/bin/cc-orch (default: ~/.local)
  --skills-dir DIR   install the skill as DIR/claude-orchestrator (default: ~/.agents/skills)
  --symlink          dev mode: link the binary and the skill back to this repo instead of copying them
  --antigravity      also link the skill into ~/.gemini/config/skills (default: if that directory exists)
  --no-antigravity   don't
  --no-skill         install only the binary
  -h, --help         show this help
EOF
}

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
prefix="$HOME/.local"
skills="$HOME/.agents/skills"
symlink=0
antigravity=auto
skill=1

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) prefix=${2:?--prefix needs a directory}; shift ;;
    --prefix=*) prefix=${1#*=} ;;
    --skills-dir) skills=${2:?--skills-dir needs a directory}; shift ;;
    --skills-dir=*) skills=${1#*=} ;;
    --symlink) symlink=1 ;;
    --antigravity) antigravity=yes ;;
    --no-antigravity) antigravity=no ;;
    --no-skill) skill=0 ;;
    -h | --help) usage; exit 0 ;;
    *) printf 'install.sh: unknown option %s\n\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

say() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

# Replace dest with a link to, or a copy of, src. A directory we didn't install is backed up, not deleted.
place() {
  local src=$1 dest=$2 marker=".installed-by-cc-orch"
  if [ "$symlink" = 1 ] && [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
    return
  fi
  if [ -L "$dest" ] || [ -f "$dest" ]; then
    rm -f "$dest"
  elif [ -d "$dest" ]; then
    if [ -f "$dest/$marker" ]; then
      rm -rf "$dest"
    else
      local backup  # outside the skills dir, where a loader would see a second claude-orchestrator
      backup="${XDG_STATE_HOME:-$HOME/.local/state}/cc-orch/backups/$(basename "$dest").$(date +%Y%m%d%H%M%S)"
      mkdir -p "$(dirname "$backup")"
      mv "$dest" "$backup"
      warn "moved the existing $dest to $backup"
    fi
  fi
  mkdir -p "$(dirname "$dest")"
  if [ "$symlink" = 1 ]; then
    ln -s "$src" "$dest"
  else
    cp -R "$src" "$dest"
    : >"$dest/$marker"
  fi
}

# A release tarball has no Makefile, only the binary.
if [ -f "$repo/Makefile" ]; then
  command -v make >/dev/null || { echo "install.sh: needs make and a C compiler (macOS: xcode-select --install)" >&2; exit 1; }
  say "building cc-orch"
  make -C "$repo" >/dev/null
else
  "$repo/cc-orch" --version >/dev/null || { echo "install.sh: $repo/cc-orch does not run here; download the release for this OS and CPU, or build from source" >&2; exit 1; }
fi

bindir="$prefix/bin"
mkdir -p "$bindir"
if [ "$symlink" = 1 ]; then
  ln -sfn "$repo/cc-orch" "$bindir/cc-orch"
  say "linked $bindir/cc-orch -> $repo/cc-orch"
else
  if [ -f "$repo/Makefile" ]; then
    make -C "$repo" install PREFIX="$prefix" >/dev/null
  else  # copy, then rename, as `make install` does: running hosts keep the old binary
    cp "$repo/cc-orch" "$bindir/.cc-orch.tmp"
    chmod 755 "$bindir/.cc-orch.tmp"
    mv -f "$bindir/.cc-orch.tmp" "$bindir/cc-orch"
  fi
  say "installed $bindir/cc-orch"
fi

if [ "$skill" = 1 ]; then
  dest="$skills/claude-orchestrator"
  place "$repo/skills/claude-orchestrator" "$dest"
  say "$([ "$symlink" = 1 ] && echo linked || echo installed) the skill at $dest"

  ag="$HOME/.gemini/config/skills"
  if [ "$antigravity" = yes ] || { [ "$antigravity" = auto ] && [ -d "$ag" ]; }; then
    mkdir -p "$ag"
    link="$ag/claude-orchestrator"
    if [ -L "$link" ] || [ ! -e "$link" ]; then
      ln -sfn "$dest" "$link"
      say "linked $link -> $dest (Antigravity)"
    else
      warn "$link exists and is not a link; left it alone. Replace it with: ln -sfn '$dest' '$link'"
    fi
  fi
fi

command -v claude >/dev/null || warn "claude is not on PATH. Install Claude Code, then run: claude auth login"
case ":$PATH:" in
  *":$bindir:"*) ;;
  *) warn "$bindir is not on PATH. Add to your shell profile: export PATH=\"$bindir:\$PATH\"" ;;
esac

"$bindir/cc-orch" --version
if [ "$skill" = 1 ]; then
  echo
  echo "Optional: to make your host agent delegate by default, add this to ~/.gemini/GEMINI.md (Antigravity)"
  echo "or your host's rules file. See docs/talker-rule.md."
  echo
  awk '/^```markdown$/ { on = 1; next } /^```$/ { on = 0 } on' "$repo/docs/talker-rule.md"
fi
