#!/usr/bin/env bash
# agent-fail-guard installation (DESIGN.md v1.6, A2).
# Run by @hermes after review. Installs the plugin into $HERMES_HOME/plugins and
# every profiles/*/plugins, then asks Hermes for a force re-discovery.
# The script itself is offline: no network, no pip, no model/provider changes.
set -eu

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

# Hermes home: explicit HERMES_HOME wins. Otherwise the Windows default
# %LOCALAPPDATA%/hermes (same location the plugin and collect use); $HOME/.hermes
# is only the last fallback when LOCALAPPDATA is unset.
if [ -n "${HERMES_HOME:-}" ]; then
  HERMES_HOME_DIR="$HERMES_HOME"
elif [ -n "${LOCALAPPDATA:-}" ]; then
  HERMES_HOME_DIR="$LOCALAPPDATA/hermes"
else
  HERMES_HOME_DIR="$HOME/.hermes"
fi

if [ ! -f "$SRC_DIR/plugin.yaml" ] || [ ! -f "$SRC_DIR/__init__.py" ]; then
  echo "agent-fail-guard: source directory incomplete: $SRC_DIR" >&2
  exit 1
fi

if [ ! -d "$HERMES_HOME_DIR/plugins" ]; then
  echo "agent-fail-guard: no plugins directory in Hermes home: $HERMES_HOME_DIR/plugins" >&2
  echo "agent-fail-guard: set HERMES_HOME to the Hermes home (Windows default: %LOCALAPPDATA%/hermes) and run again." >&2
  exit 1
fi

# install_into returns 0 when installed, 2 when source equals target.
install_into() {
  plugins_dir="$1"
  dest="$plugins_dir/agent-fail-guard"
  if [ "$SRC_DIR" = "$dest" ]; then
    echo "agent-fail-guard: source equals target, skipped: $dest"
    return 2
  fi
  mkdir -p "$dest/tests"
  cp "$SRC_DIR/plugin.yaml" "$SRC_DIR/__init__.py" "$SRC_DIR/README.md" "$SRC_DIR/install.sh" "$dest/"
  [ -f "$SRC_DIR/README.de.md" ] && cp "$SRC_DIR/README.de.md" "$dest/"
  cp "$SRC_DIR"/tests/*.py "$dest/tests/"
  echo "agent-fail-guard: installed into $dest"
}

installed_profiles=""
skipped_profiles=""

if install_into "$HERMES_HOME_DIR/plugins"; then
  installed_profiles=" default"
else
  rc=$?
  if [ "$rc" -eq 2 ]; then
    skipped_profiles="$skipped_profiles default (source equals target)"
  else
    exit "$rc"
  fi
fi

for profile_dir in "$HERMES_HOME_DIR"/profiles/*; do
  [ -d "$profile_dir" ] || continue
  profile="${profile_dir##*/}"
  if [ ! -d "$profile_dir/plugins" ]; then
    echo "agent-fail-guard: profile $profile skipped: no plugins directory ($profile_dir/plugins)" >&2
    skipped_profiles="$skipped_profiles $profile (no plugins directory)"
    continue
  fi
  if install_into "$profile_dir/plugins"; then
    installed_profiles="$installed_profiles $profile"
  else
    rc=$?
    if [ "$rc" -eq 2 ]; then
      skipped_profiles="$skipped_profiles $profile (source equals target)"
    else
      exit "$rc"
    fi
  fi
done

# Force re-discovery: enabling tells the running gateway/profile to re-read plugins.
if command -v hermes >/dev/null 2>&1; then
  hermes plugins enable agent-fail-guard || \
    echo "agent-fail-guard: 'hermes plugins enable' failed for the default profile" >&2
  for profile_dir in "$HERMES_HOME_DIR"/profiles/*; do
    [ -d "$profile_dir/plugins" ] || continue
    profile="${profile_dir##*/}"
    hermes -p "$profile" plugins enable agent-fail-guard || \
      echo "agent-fail-guard: enable failed for profile $profile" >&2
  done
else
  echo "agent-fail-guard: 'hermes' not on PATH - run 'hermes plugins enable agent-fail-guard' manually" >&2
fi

echo "agent-fail-guard: installed profiles:${installed_profiles:- none}"
echo "agent-fail-guard: skipped profiles:${skipped_profiles:- none}"
echo "agent-fail-guard: done. Compact running bot chats (/compact) afterwards."
