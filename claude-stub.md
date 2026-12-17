---
name: tag
description: Run Dave's standalone Tag media library skill for movie and TV metadata, artwork, clear logos and intro or credit markers. Use for /tag (audit, fill, complete, markers, logos, enrich, thumbs, kinds, remove, managers, upcoming, downloads, health, tidy, library, news, request, match, replace, kept, undo, auto, setup, progress, stop, settings, doctor) and explicit Tag media library requests. Excludes Git tags and editing or deploying the Synology Tag application.
---

This is a discovery stub. The installation lives on the external drive and is shared with Codex; nothing is copied here.

1. Verify external storage: python3 -B "/Volumes/Storage/AI Projects/tools/storage/external_run.py" status. Require UUID 2A0927D0-1DF5-4A5D-BB9D-7899ABAB3ED1; if the drive is missing, stop and tell Dave.
2. Read and follow "/Volumes/Storage/AI Projects/projects/tag-skill/tag/SKILL.md". Where it says `./run` or `$tag`, that means the launcher "/Volumes/Storage/AI Projects/projects/tag-skill/run" and /tag. Never copy the project, runtime, credentials or .state anywhere else.
3. Arguments after /tag go to the launcher unchanged:
   - /tag (no arguments): run the launcher with no arguments. It uses the saved default action and saved media locations. When thumbnail folders are saved it then makes their missing thumbnails too (the "thumbs" part of the JSON), so a bare /tag does everything. If it answers setup_required, ask Dave which movie and/or TV parent folders and which default action to save; never infer them from examples, earlier chats or the Synology app.
   - /tag audit | fill | complete | markers | logos | enrich: that action. --fast is passed through for complete and markers only when Dave says it.
   - /tag progress, or Dave asking how Tag is doing: run the launcher's progress command and answer in plain words. It never stops or disturbs a run.
   - /tag thumbs: hidden 16:9 thumbnails for videos in extra folders Dave names (launcher: thumbs --folder "/absolute/folder", repeated; --save only when he asks to remember them). See "Thumbnails for other video folders" in the shared SKILL.md.
   - First use, setup_required or "go through the settings": launcher setup, then the interview in "First run: ask, don't guess". Dave's copy is already set up (interviewed).
   - /tag upcoming, or "what's on TV today / this week", "what movies are coming out": launcher upcoming --days N (1 = today, 31 = a month); answer from its list.
   - /tag downloads, or "what's downloading", "what came in", "did anything fail": launcher downloads --days N; answer from its lists. Reading only.
   - /tag health (read-only check), /tag tidy (left-behind files: list, then --confirm after Dave's yes), /tag library --about … (library questions), /tag news (what's new), /tag request (look up; add or search only with --confirm after Dave's yes). See "Housekeeping and questions".
   - /tag auto (regular full run, top-up of existing NFOs, adopting the Tag app's markers, auto tidy), /tag match (right title for a folder), /tag replace (one kind for one title, optional --source picture), /tag kept (copies of removed files). See "Running by itself, and fixing things by hand". Dave's auto: full run every 24 h, top-up on, adopt markers on, tidy off.
   - Progress ("how's it going?"): run the launcher's progress and SHOW it with the visualize widget (mcp__visualize__show_widget after its read_me): bars for titles and for episodes needing markers, the estimate, what it is on, files made / markers updated, the listener's state. See "Showing progress". Dave asked for this 2026-12-17. Answer within seconds: ONE launcher call (progress), then the widget straight away. No other commands first (no log reading, file counting, process listing or walking the media share); look into anything odd only after the answer is on screen, and only if it matters.
   - /tag undo, /tag kept --older-than, /tag auto --quiet / --notify / --daily-summary: see "Looking after itself". Dave's alerts go through tools/notify/notify_dave.py (email); quiet hours and the daily summary are off.
   - /tag managers: Sonarr/Radarr connection (read-only) and the listener's state. The listener runs on this Mac as the launchd agent cloud.tag-skill.listener (listener-mac.sh); see "Sonarr, Radarr and the listener".
   - /tag kinds ("don't fill banners from now on"): launcher kinds --off <kind> / --on <kind>; plain kinds shows the choices. See "Choosing what Tag fills".
   - /tag remove ("remove all banners"): launcher remove --kind <kind>, list first, then --confirm only after Dave says yes to the counts. See "Removing a kind of file" in the shared SKILL.md.
   - /tag stop: ask a run to end cleanly after the title it is on (launcher: stop).
   - /tag settings: show the saved profile. /tag doctor: dependency and credential check (never print keys).
4. Missing clear logos after fill, complete or logos: follow "Logo completion" in the shared SKILL.md. Dave's choice (2026-12-15): create them with the Runway connector (generate the title-only logo from the local poster/banner reference, then its background removal for real transparency), check spelling, edges and transparency, and install with the launcher's install-logo. If Runway is not connected, list the outstanding logos in the answer so Codex can generate them later.
5. The Synology Tag application (projects/tag, the container on the NAS) and Codex's registration (~/.codex/skills/tag) are separate: do not modify, disable or uninstall either.
