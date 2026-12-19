#!/bin/sh
# One-step install: sets up the tools in this folder (first time only), then adds the
# "tag" skill to Claude Code (~/.claude/skills) and Codex (~/.codex/skills) if you use them.
# Run it again after moving this folder. Remove the skill by deleting those tag folders.
set -eu
cd "$(dirname "$0")"
here="$(pwd -P)"
case "$here" in
  "/Volumes/Storage/AI Projects/"*) echo "This is the maintainer's own copy; its skill files are set up by hand."; exit 0 ;;
esac
[ "$(uname -s)" = Darwin ] || { echo "Sorry: this skill's setup needs a Mac."; exit 2; }
[ "$(uname -m)" = arm64 ] || { echo "Sorry: this skill's setup needs a Mac with Apple silicon (M1 or newer)."; exit 2; }
if [ ! -x ".runtime/env/bin/ffmpeg" ] || [ ! -x ".runtime/bin/tag-ocr" ]; then
  echo "Setting up the tools in $here/.runtime (a few minutes, one time)..."
  sh ./bootstrap-mac.sh
fi
mkdir -p keys
chmod 700 keys
added=""
for app in "$HOME/.claude" "$HOME/.codex"; do
  [ -d "$app" ] || continue
  mkdir -p "$app/skills/tag"
  cat > "$app/skills/tag/SKILL.md" <<STUB
---
name: tag
description: Tag movie and TV library skill: fills in missing metadata (NFO files), posters, backgrounds, clear logos, episode pictures and intro or credit markers, and makes thumbnails for other video folders. Use for tag requests about a media library (audit, fill, complete, markers, logos, enrich, thumbs, progress, settings, doctor). Not for Git tags.
---

This is a pointer. The skill is installed in "$here".

1. Read and follow "$here/tag/SKILL.md". Where it says ./run or \$tag, that means the launcher "$here/run".
2. Arguments after the skill's name go to the launcher unchanged. With no arguments, run the launcher with no arguments: it uses the saved action and folders. If it answers setup_required, ask which movie and/or TV folders to use and which action to save; never guess them.
3. If the person asks how a run is going, run the launcher's progress command and answer in plain words. It never stops or disturbs a run. To end a run early, use the launcher's stop command: the run finishes the title it is on and stops cleanly.
5. Choosing what gets filled ("don't fill banners from now on"): the launcher's kinds command with --off or --on for the kinds the person named.
8. Health checks, tidying, library questions, what's new and adding a title: see "Housekeeping and questions" in tag/SKILL.md. Anything that changes or deletes is listed first and done only after the person's yes.
9. Fixing one title (wrong match, replacing a picture), kept copies of removed files, and the switches for running by itself: see "Running by itself, and fixing things by hand" in tag/SKILL.md.
10. Quiet hours, alerts, undo and clearing old kept copies: see "Looking after itself" in tag/SKILL.md.
11. After a run with no arguments, when its result or the progress command shows inbox, run the launcher's inbox command and deal with each item as "The inbox" in tag/SKILL.md says. It holds what the listener left for an assistant: downloads to judge, logos to make, pictures to look at.
7. First use: run the launcher's setup command and ask the person the first-run questions in tag/SKILL.md (folders, what to fill, keys, other video folders, Sonarr and Radarr) before doing anything else.
6. Removing files ("remove all banners"): run the launcher's remove command without --confirm first, report the counts, and add --confirm only after a clear yes.
4. If doctor shows a key as not available, explain that the free provider keys go in "$here/keys" (see README.md) and never ask for a key in chat.
STUB
  added="$added $app/skills/tag"
done
if [ -z "$added" ]; then
  echo "Tools are ready, but no Claude Code or Codex folder was found."
  echo "Tell your AI assistant: read and follow $here/tag/SKILL.md"
else
  echo "Installed the tag skill:$added"
  echo "Next: put your free provider keys in $here/keys (see README.md), then start a new chat."
fi
