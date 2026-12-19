# Storage policy

Use /Volumes/Storage/AI Projects for this project's source, builds, temporary files, test evidence and supported caches. Invoke /Volumes/Storage/AI Projects/tools/storage/external_run.py; read /Volumes/Storage/AI Projects/AGENTS.md for the current policy. Stop if the drive is unavailable; never fall back to internal storage. Credentials and OS-managed data stay in their normal locations.

# This project

Public repository (dsnyder-cloud/tag-skill): every commit on main is public. Keep real folder names, library titles and private notes out of commits; never push the local branch private-history-main to origin. The skill itself is tag/SKILL.md; run it through ./run; tests are in tests/. Assistants find it through a small stub: claude-stub.md (Claude Code, ~/.claude/skills/tag/SKILL.md) or codex-stub.md (Codex, ~/.codex/skills/tag/SKILL.md). Both use this one checkout, its settings in .state and the same credentials. Change both stubs together.
