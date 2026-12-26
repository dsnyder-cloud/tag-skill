# Tag skill

A skill for AI assistants that looks after a movie and TV library on your Mac or network drive
when you ask in plain words. It also indexes photo folders, makes thumbnails in other video
folders and can help keep download managers and a media player's catalog up to date.
It has several parts, and **you use only the ones you want**.

[See the Tag website](https://dsnyder.cloud/tag).

| Part | What it does | Needs |
|---|---|---|
| **Fill in what's missing** | Details (`.nfo`), posters, backgrounds, banners, season posters, episode pictures and clear logos for every movie, show and episode | Three free keys |
| **Intro and credit markers** | `.edl` files for TV episodes, found by listening to the episodes and reading the title and credit frames on your Mac. The slowest part, so it always goes last and never holds anything else up | Nothing extra |
| **Trailers** (off until you ask) | Each movie's and show's trailer saved beside it as `trailer.mp4` | A small extra download of tools |
| **Thumbnails for other videos** | Hidden 960 × 540 JPEGs beside videos in extra folders, including subfolders | Nothing extra |
| **Photo indexing** | A local catalog and hidden, upright, aspect-preserving JPEG thumbnails beside supported photos | Nothing extra |
| **Catalog refresh and alerts** | Optional commands to refresh a player's catalog, announce a newly imported movie or updated show, or report sustained problems by email or another method | SMTP or your own command |
| **Housekeeping** | A health check of the folders, tidying files left behind when a video is replaced, and removing a whole kind of file | Nothing extra |
| **Sonarr, Radarr and SABnzbd** | Answers about your library, what's on, what's downloading and what's new; adding a title; running Tag by itself when something is imported; keeping the apps' Activity in order when downloads get stuck | Those apps and their keys |

**You don't have to use all of it.** Tell the assistant what you don't need and Tag leaves it
alone. Some examples:

- Only want questions answered from Sonarr and Radarr, and no files added to your library?
  Connect them and skip the folders and the three keys.
- Only want artwork and details, and don't use Sonarr or Radarr? Skip that part; nothing else
  depends on it.
- Want details and backgrounds but no posters or banners? Say "don't fill posters or banners"
  once. Each kind of file has its own switch.
- Only want thumbnails or local metadata for clips, photos or a mix of the two? The video-thumbnail,
  video-metadata and photo-indexing actions work independently, with no provider keys.

The first time you use it, the assistant asks which parts you want and sets up only those.

**Trailers, if you want them.** Say "download trailers too" and Tag saves each movie's and
show's trailer beside it as `trailer.mp4`. Official red-band trailers are preferred when listed by the metadata provider, otherwise ordinary trailers; higher reported source resolution breaks ties. For missing trailers Tag can check the saved TMDB ID for a better official alternate without changing the NFO link. Downloads prefer the highest available resolution up to 1080p, converting VP9/AV1 or other incompatible codecs to H.264/AAC MP4 without upscaling. It is off
unless you ask, takes about 30 to 60 MB a title, and fetches a few dozen per run so a big
library fills in over some days; "download every missing trailer now" fetches them all in one
go, beside whatever else Tag is doing. New titles get theirs when they are imported. The link
stays in the details file, so a player can fall back to it, and a trailer you already have is
never replaced. Run `./trailer-tools-mac.sh` once to add the downloader (and again if trailers stop
arriving: it updates it). After several dozen downloads in a day YouTube tends to turn further
ones away, and age-restricted trailers need a sign-in. For both you can let Tag use a browser
you're signed in to ("use my Chrome sign-in for trailers"). That is off unless you ask, because
the downloads then run under your own account; Tag still tries each trailer without it first. If browser sign-in is inaccessible, Tag pauses the trailer batch, preserves retryable work, and reports the sustained shared failure through its health checks rather than recording each trailer as unavailable.

An explicit quality-only audit of existing trailers (the managed Python entry point
`tag/scripts/trailer_upgrade.py`, then `--confirm` for bounded batches) checks
the original resolution and only replaces a verified higher-resolution MP4/M4V.
It leaves existing NFOs and red-band choices alone, resumes from a local receipt,
while source checks can run beside the regular scan. Bounded, single-writer upgrades share the download lane and yield to regular trailer batches. `--status` shows aggregate progress, including planned upgrades.

Once in a while a title has no background picture on any of the three sites. Some players hide
a title without one, so Tag then saves a plain background that says "No fanart available" in
its top right corner ([example](docs/no-fanart-example.jpg)), tells you which titles got one,
and swaps in a real picture if one appears later. Your own picture is never replaced.

Ordinary fills add missing files and keep your own artwork. Optional metadata top-ups add missing
fields without replacing existing ratings; Tag can improve its own marker files and replace the
placeholder backgrounds it made. It never uploads your videos. Manual removal, tidying and
adding/searching titles in Sonarr or Radarr are previewed first and require confirmation.
Optional automatic upkeep can make safe repairs, and you can separately authorize replacing
wrong or damaged downloads (which deletes a video and searches again). Nothing runs by itself
unless you enable the listener or arrange your own schedule. The sidecar files follow naming
conventions understood by media players such as Kodi, Jellyfin, Emby and Plex (with local assets).

This is the assistant-driven sibling of [Tag](https://github.com/dsnyder-cloud/tag), the
self-hosted app with a web page. You don't need the app to use the skill.

## What you need

- A **Mac with Apple silicon** (M1 or newer). The installer doesn't work on Intel Macs, Windows
  or Linux (see "How it works" for a manual Linux setup).
- An AI assistant that uses skills and can run commands on your Mac, such as:
  - **Claude Code** (in the Terminal, or the Code tab of the Claude desktop app)
  - **Codex** (OpenAI's coding assistant)
- About 1 GB of free space for the skill's own tools.
- **Free keys** from the three services Tag gets its information from (step 4 below). Only
  needed if you want details and artwork filled in. You do not need them for local photo
  indexing, video thumbnails or local housekeeping.
- A library with **one folder per movie** and, for shows, **one folder per show** with
  `Season 1`, `Season 2`… folders inside and episode files named like `S01E02` or `1x02`.

## Install (about 10 minutes)

1. **Download the skill.** On this page, click the green **Code** button, then **Download ZIP**.
   Open the ZIP, and move the `tag-skill` folder somewhere it can stay, for example your
   Documents folder. If you know git, you can clone the repository instead.

2. **Open Terminal.** Press Command + Space, type `Terminal` and press Return.

3. **Run the installer.** Type `sh ` (with a space after it), drag the `install.sh` file
   from the `tag-skill` folder into the Terminal window, and press Return.
   It downloads Python, ffmpeg and a sound-matching tool into the skill's own folder, builds a
   small text reader that uses your Mac's built-in text recognition, and adds the skill to
   Claude Code and Codex. Everything it downloads stays in that folder.
   If your Mac asks to install the "command line developer tools", click **Install**, wait
   for it to finish, then run the installer again.

4. **Add your keys** if you want metadata and artwork. Get your own API key from each of these
   (all free for personal use; check each site's terms):
   - [The Movie Database](https://www.themoviedb.org/settings/api) (movies)
   - [TheTVDB](https://thetvdb.com/api-information) (TV shows and episodes)
   - [fanart.tv](https://fanart.tv/get-an-api-key/) (clear logos and extra artwork)

   The installer made a `keys` folder inside `tag-skill`. In it, make three plain text files,
   each holding just the key: `tmdb_api_key`, `tvdb_api_key` and `fanart_api_key` (no `.txt`
   ending). In TextEdit choose Format › Make Plain Text before saving. The keys stay on your
   Mac; don't paste them into a chat.

5. **Start a new chat** in your AI assistant and say "set up tag". The first time, it asks you
   a few questions and saves your answers: which parts you want, where your movies and TV shows are, what a plain
   "run tag" should do, which kinds of file you want (everything is on unless you say
   otherwise), whether you have other video folders that should get thumbnails, and whether
   you use Sonarr or Radarr. It also checks that the tools and relevant keys are found.
   The independent photo action is set up by asking Tag to index your photo folders.
   Say "go through the tag settings again" whenever you want to change them.

## Use it

Ask in plain words and give the full location of your folders (drag a folder into the chat or
Terminal to paste its location):

- "Run a tag audit on /Volumes/MyMedia/Movies and /Volumes/MyMedia/TV Shows." A check only:
  it reports what is missing and changes nothing. Start here.
- "Run tag fill on those folders." Adds missing details, artwork and logos.
- "Top up the details of the titles I already have." Enriches existing NFOs, for example with
  additional cast, ratings, trailer links and country information. If Radarr has a Rotten
  Tomatoes critic score, it is stored separately as a Tomatometer rating out of 100, without
  replacing IMDb, TMDB or an existing critic score.
- "Run tag markers on my TV folder." Adds intro and credit markers. This reads every episode,
  so a large library takes hours the first time.
- "Run tag complete." Fill and markers together: details and artwork for everything first,
  then the markers. Once it reaches the markers it steps aside: anything else you ask for
  starts at once and the markers wait for it.
- "Download the trailers too." Turns trailers on (see above). "Download every missing trailer
  now" fetches them all without waiting for the next runs.
- "Save those folders and make complete my default." After that, just "run tag" does it.
- "Make thumbnails for the videos in /Volumes/MyMedia/Home Videos, and remember that folder."
- "Index my photo folders and make thumbnails for my media player." Creates a local photo
  catalog with small JPEGs beside the originals, preserving the photos' own shape.
- "How is tag doing?" Works while a long run is going, without interrupting it.
- "Stop tag." Whatever is running finishes the title (for markers, the season) it is on, then
  stops cleanly. A run you start afterwards is not affected.
- "Don't fill banners or posters from now on." Everything is on to begin with; Tag remembers
  what you turn off and stops making and reporting it.
- "Remove all banners." Tag lists how many files it found and deletes them only after you say
  yes. It works for banners, backgrounds, posters, season posters, logos, episode pictures,
  NFO files, markers and video thumbnails, and never touches your videos.
- "Run a tag health check." Looks for empty or tiny videos, folders with no video, leftover
  samples, episodes in the wrong season folder, duplicate titles and files left behind by a
  replaced video. It only reports.
- "That folder is the wrong movie; it's TMDB number 603." Tag remembers the right title for the
  folder and fills it.
- "Replace the poster for Dune" or "use this picture as its background." The old file goes to
  Tag's kept copies first.
- "What copies has tag kept?" Everything Tag removes is copied first, so "put them back" works
  until you tell it to delete the copies.
- "How's it going?" during a run: how far along, how many episodes are left and about when it
  will finish.

  Assistants should use the live `./run progress` results to show a native rich or interactive
  dashboard in chat whenever the client supports one. Progress bars, title and episode counts,
  ETA, listener and inbox queues, manager status and scan receipts make useful elements.
  The design is up to the assistant; it need not match any particular image. Always use actual
  live data or clearly labelled last-recorded observations, and mark unavailable data as unknown.

  As an optional fallback or on request, `./run health-card --output /path/to/tag-status.png`
  creates a ready-to-display PNG using the bundled Pillow dependency. It combines progress
  receipts with bounded read-only manager requests and doesn't walk media or trigger repairs.
  Display a concise text report if the client has no suitable visual capability.

  ![Example of a possible progress layout, with made-up numbers](docs/progress-example.svg)

  This is just one illustrative layout; any assistant may use the client's own visualization
  tools with the real results.

- "Don't do marker work between 6 pm and midnight." Quiet hours; imports are still handled.
- "Tell me when something goes wrong." Tag runs a command of yours (an email script, a
  notifier) when an import fails or the share or Sonarr/Radarr stay away. Optional daily summary.
- "Have my media player refresh when Tag finds new videos." With a configured catalog command,
  Tag can request a targeted refresh instead of making a player wait for its next scan.
- "Undo what tag did this morning." Files a run made are moved to the kept copies.
- "Clear kept copies older than 30 days."
- "Tidy up my library." When a video is replaced by a better copy, its old details, picture
  and markers are left behind under the old name. Tag lists them, and after your yes moves
  the details and picture to the new video and deletes what belongs to nothing.

Good to know:

- **Second runs are quick.** Tag remembers folders that haven't changed and skips them.
- **Try a copy first.** Point Tag at a small test folder before your whole library.
- **Missing logos.** When no service has a logo for a title, Tag lists it. An assistant that can
  make images can create one from the poster and install it; otherwise the list tells you which
  ones are outstanding.
- **Don't scan a folder that is still downloading.** Movie and TV files that are still being
  copied are left for the next run; extra video and photo scans defer files changed in the last
  two minutes.

## Other video folders and photo indexing

These are independent of the movie/TV library and of each other. Choose folders outside the
movie and TV libraries; the same folder can hold a mix of videos and photos, and you can run
the relevant actions independently. Empty folders and unrelated file types have nothing to do.

```sh
./run thumbs --folder "/absolute/Clips" --folder "/absolute/Downloads" --save
./run thumbs                    # rescan the saved video folders
./run metadata                  # missing NFOs in the same saved video folders
./run photos --folder "/absolute/Photos" --folder "/absolute/Downloads" --save
./run photos                    # rescan the saved photo folders
./run progress
```

Each `--save` replaces that action's complete saved folder list. Without `--save`, explicit
folders apply only to that run. All three actions scan subfolders (including ordinary names such as
`@creator`), skipping hidden, linked, recycle and named NAS system folders such as `@eaDir`.

- **Video metadata:** `./run metadata` recursively creates a same-basename
  `video.nfo` for settled videos in the saved thumbnail folders, or use repeatable
  `--folder` for a one-time selection. It reads embedded container tags and
  filename evidence, records technical details, leaves uncertain fields empty,
  and never replaces existing NFOs or edits videos. No online lookup. The `nfo`
  kind switch applies. Schedule this action independently of thumbnails if desired (pass only the roots
  that should get NFOs if some folders need thumbnails alone);
  `--limit N` bounds each folder's new probes per pass. A successful batch refreshes
  its catalog once through the existing after-run hook; failures retry with backoff.

- **Video thumbnails:** `video.mp4` gets a hidden `.video.mp4.jpg` beside it, a 960 × 540
  JPEG under 500 KB. Tag picks a frame about a tenth of the way in and tries later frames
  when the first is nearly black. Wider videos are cropped to 16:9; narrow and vertical
  videos are placed over a blurred version of the frame. A thumbnail you already have,
  including a downloaded source thumbnail, is left alone. If you configure an after-run
  catalog hook, newly discovered settled video files count even if their thumbnail is already
  present or could not be made, and the hook runs once for each affected root.
- **Photo thumbnails and index:** `IMG_1234.heic` gets `.IMG_1234.heic.jpg`, an upright JPEG
  on the photo's own aspect ratio at most 960 pixels on its longer edge. EXIF orientation is
  applied and original metadata is not copied into the thumbnail. Tag supports JPEG, PNG, GIF
  (first frame), TIFF, WebP, BMP, and supported HEIF/HEIC, AVIF and DNG files; on macOS it uses
  the system decoder when Pillow cannot open a photo. A private SQLite catalog lives in
  `.state/photos.sqlite3` and stores paths relative to each root. This is local indexing,
  not photo upload or a cloud photo service. Original photos and existing thumbnails are not
  modified; decode errors are reported.

A plain configured `./run` includes saved video-thumbnail folders between details/artwork and
markers (named library actions do not). Photo and local video metadata scans run separately
as `./run photos` and `./run metadata`. There is no built-in timer for these extra-media scans;
use your own OS scheduler if desired. `./run progress` shows their separate progress.

If the NAS or a metadata service is unavailable, queued imports are retained and retried
every five minutes until the service recovers; a prolonged outage can alert you without
discarding the import. The listener retries missed-import history checks during a manager
outage without advancing its last successful timestamp.

## Sonarr, Radarr and SABnzbd (optional)

If you use any of these, Tag can connect to them. You can use this part without the rest, or
the rest without this part. With it you can ask:

- "What's on TV today?" or "what movies come out in the next month?"
- "What's downloading?", "what came in yesterday?", "did anything fail this week?"
- "How big is my library?", "what do I have in 4K?", "which shows are missing episodes?",
  "what takes the most space?", "what did I add this month?"
- "Which movie series have I started but not finished?"
- "Which movies and shows have no English subtitles?" (a report; Tag doesn't fetch subtitles)
- "What's new this week?" What arrived, and what Tag added or removed.
- "Add Severance." Tag looks it up, shows you the matches and what it would do, and adds it
  only after you say yes. The same goes for "search for the missing episodes of …".

### Looking after the apps

Sometimes a download finishes but stays in Activity: the file was imported and the app never
recorded it, the app blocked the import because the release was named a little differently, or
the download failed in a way the app won't clean up. Ask "check Sonarr and Radarr" (or "why
is nothing importing?") and Tag compares each app's Activity with what is really there.

It makes safe, non-destructive repairs: it clears downloads that are already
in your library, clears failed downloads the app will never handle, and imports a blocked
download when the release's own name is the title the app expects (a name that only leaves
the subtitle off counts, as long as the year agrees). Everything else it shows you. A download that turns out to be a different film can be thrown away and searched for
again, and so can a library video that is damaged; both wait for your yes.

Say "keep Sonarr and Radarr in order by yourself" and Tag does the safe repairs on every run
and, with the listener, every hour. Tag verifies already-present episode files before requesting a
targeted Sonarr series rescan, checks unresolved imports every five minutes, and, if enabled, sends one grouped
alert only after repeated unsuccessful checks. No rejection or redownload is triggered by a missing
database record; transient preview failures are retried automatically.
You can also give a standing yes for replacing wrong or damaged downloads. The first-run
questions ask about both.
Tag also repairs unassigned single episodes whose release uses the episode air year and partial season packs whose exact series, episode numbers and titles prove the remaining files match. It does not override ambiguous mappings. Turn off alerts independently of automatic upkeep with `./run auto --notify off`.

The report also says when the apps are struggling (their own warnings, a database that
couldn't be written to, a log level that is too chatty, a download program that doesn't pause
while unpacking), and the assistant can explain what to change. With SABnzbd connected, it
also reports speed, queue, history, errors and separate free-space values for the incomplete
and completed download locations. Warning counts are separate; the two locations may share a
disk, so do not add their free-space figures together. Tag doesn't change general app settings.

It also makes Tag better at its main job:

- It uses the database ID Sonarr and Radarr already hold for each title, so a folder is
  matched exactly instead of by its name.
- It can run by itself when something new is imported. A small listener on your Mac waits for
  Sonarr and Radarr to say a file arrived, then runs Tag on just that movie or show. If your
  Mac was off or asleep, it asks them what it missed and catches up.

If you want Tag to look after the library without being asked, turn on the listener and tell
the assistant "run tag by itself once a day". It then does a full run every 24 hours as well
as one for each import: the second look for artwork that wasn't available yet, and for folders
you copied in by hand. "Also top up details in existing files" adds ratings, cast and trailers
that appear later. Both are off until you ask.

The listener also looks after itself: if this computer's address changes it corrects its own
webhook in Sonarr and Radarr, and on a Mac it reconnects the media share when that drops.

Some things need judgement or a tool the listener doesn't have: a download that might be the
wrong film, a title with no logo anywhere, a new picture nobody has looked at. The listener puts
those in Tag's inbox, and whichever assistant you use next deals with them when you run Tag
(`./run inbox` shows the list). If your assistant has a command line, Tag can also start it by
itself when something lands in the inbox: tell the assistant "have tag start you when its inbox
has something". It's one setting, the command to run, so changing assistants later means changing
that one line. Nothing is started while the inbox is empty, and it's off until you ask.
Only one assistant runs at a time; the helper stops after two hours, and any one item can
launch it at most once a day and three times in all. Unresolved items can be set aside for you
with a reason, without repeatedly launching the assistant. Review the command and give it
only the access it needs: it runs with your account and the permissions you configure.

### Optional refresh, announcement and alert hooks

The listener can call your own local commands; all are off until explicitly configured.
They are distinct so a busy library needn't generate a stream of messages.

| Setting (on `./run auto`) | When it runs |
|---|---|
| `--after-run 'command'` | When a run that may have written library files ends, including a completed import. The command is started without waiting for it. Targeted title runs set `TAG_TARGET` to the title folder. Standalone extra-video scans pass each affected root through the same variable, once per changed root, including newly detected videos that already have thumbnails. Unchanged extra-video scans and photo scans stay quiet. A full library run leaves `TAG_TARGET` unset; audits do not request a refresh. |
| `--announce 'command'` | After the listener finishes a new movie or updated show with no problem or file still arriving. It passes one message as the last argument, such as `Added: Film Title` or `Show updated: Series Title`. Repeated announcements for the same title are limited during a six-hour window, not sent for each episode. Full scans and extra-video scans don't send announcements. |
| `--notify 'command'` | Alerts when an import fails permanently or repeatedly, the share stays away, manager history, webhook or health checks repeatedly fail, or the regular full run fails. Retryable work stays queued. The message is the last argument; successful alerts are deduplicated and failed deliveries retry. |
| `--daily-summary on` | One summary of imports and problems a day through your alert command. |

**Choose your notification method.** Use an existing email, push-notification or messaging
helper as the command, or use the bundled SMTP email helper. Tag passes a single plain-text
message as its final argument, with the subject on the first line. It does not invoke a shell,
and checks the command's exit status. A successful notification is limited to once per
incident per six hours; a failed notification is not counted as sent. Transport setup is
optional; an independently scheduled health check is useful if the listener or Mac itself
stops running.

For SMTP, create a private JSON config outside the tracked checkout (example values only):

```json
{
  "host": "smtp.example.com",
  "port": 465,
  "tls": "ssl",
  "username": "alerts@example.com",
  "password_file": "/absolute/private/smtp-password.txt",
  "from": "alerts@example.com",
  "to": ["owner@example.com"]
}
```

Use the provider's app password in a separate local file. Set both private files to mode
600; never paste passwords into the command, commit them, or share them with an assistant.
Use `"tls": "starttls"` and port 587 when your provider requires STARTTLS. Certificate
validation remains enabled. Configure the command using the actual absolute script path:

```sh
./run auto --notify 'python3 -B "/absolute/tag-skill/tag/scripts/notify_email.py" --config "/absolute/private/smtp.json"'
./run auto --notify off
```

The listener sends a one-time test once enabled. For a custom delivery method, replace
the command with the supported helper for that service (the last argument must accept the
notification text; exit nonzero if delivery fails). Keep alert and announcement settings
separate.

| `--assistant 'command'` | Launches your chosen command-line assistant when a new inbox item needs judgment. |

For example, supply the absolute command for a local script that understands your player's
catalog-refresh API (Tag does not provide one for a particular player). Have that script use
`TAG_TARGET` to request the specific title or video root, with an appropriate fallback when
the variable is unset. Whether a receiving catalog can prioritize the targeted refresh is
up to that player. Turn command hooks off with `off`; use `./run auto` to see their status.
The commands run with your own permissions: review them before configuring them, use only
programs you trust, and keep credentials out of the commands and chat.

An import is handled right away even when a full run is in progress: Tag does the new title
beside the full run, which carries on. Skip markers take the longest, so the listener makes them
last, behind everything else. The same goes for a full run: once details, artwork and trailers
are done it steps aside to make markers. Whatever you start meanwhile goes ahead at once, and the
markers stand back until it is done.

Tag reads from these apps. The exceptions are adding a title or starting a search, and the
upkeep described above; both happen only when you ask and confirm, or after you turned upkeep
on. It only corrects its own listener webhook, never reconfigures or restarts the apps, and
never pauses a download.

Tell your assistant "connect tag to Sonarr and Radarr" and it walks you through it: the
addresses, an API key from each (saved in the `keys` folder as `sonarr_api_key`,
`radarr_api_key` and `sabnzbd_api_key`), and, if you want the listener,
`./listener-mac.sh install` and a Webhook connection in each app's Settings › Connect.
`./listener-mac.sh remove` takes the listener away again; `stop` pauses it and `start` resumes
it. If the listener is set up but isn't running, an ordinary Tag run starts it, unless you
paused it yourself. Anyone on your home network who knows
the webhook address can ask Tag to look at a folder in your library, and nothing more; the
address contains a long random secret.

## Other AI assistants

Any assistant that can read files and run commands on your Mac can use the skill. After step 3,
tell it: "Read and follow the instructions in `<the tag-skill folder>/tag/SKILL.md`; its `./run`
means `<the tag-skill folder>/run`." A chat that can't run commands on your Mac can't reach
your folders.

## Update or remove

- **Update:** download the new ZIP and copy its contents over your `tag-skill` folder, keeping
  your `keys`, `.state` and `.runtime` folders (`.state` holds your saved folders and scan
  history; names starting with a dot are hidden in Finder: press Command + Shift + . to see them).
  Run `install.sh` again.
- **Remove:** delete the `tag-skill` folder, and the `tag` folders in `~/.claude/skills`
  and `~/.codex/skills`. The files Tag added to your library stay.

## How it works (for the curious)

- `run` is the launcher. `./run doctor` checks tools and keys, `./run settings` shows saved
  choices, `./run progress` reports on a run in progress, `./run stop` ends one cleanly after its current
  title, `./run kinds --off banner` stops one kind being filled, `./run remove --kind banner` lists one
  kind of file (add `--confirm` to delete them), `./run activity` compares Sonarr's and Radarr's
  Activity with the library, `./run trailers` fetches every missing trailer once
  `./run kinds --on trailer` has turned them on, and
  the library actions are `audit`, `fill`, `logos`, `markers`, `complete`, and `enrich`;
  standalone extra-media actions are `thumbs`, `metadata` and `photos`:

      ./run audit --movies "/absolute/Movies" --tv "/absolute/TV Shows"
      ./run configure --default complete --movies "/absolute/Movies" --tv "/absolute/TV Shows"
      ./run
      ./run thumbs --folder "/absolute/Other Videos" --save
      ./run metadata --folder "/absolute/Other Videos"
      ./run photos --folder "/absolute/Photos" --save

  See `./run --help` for all commands. Folders given on the command line are used for that run only. `--target "/absolute/title
  folder"` limits a run to one title, `--full` opens every folder again, and `--fast` (with
  `markers` or `complete`) listens to shorter stretches of each episode.
- Output is JSON. An exit status of 1 means there were issues to read, not that nothing was done.
- One general run at a time works on details and artwork, with a priority lane for individual
  imports. Marker work and `./run trailers` each have a lane of their own, so they never keep
  another run out: a full run moves to the markers lane when it gets that far, marker work
  pauses while any other run is going, and `./run progress` shows separate activity. Extra-video
  metadata and photo scans also have independent locks.
- Saved choices, scan history, sound fingerprints and backups live in `.state`; tools in
  `.runtime`; keys in `keys`. None of them are in Git. Keys can also come from the files named
  by `TMDB_API_KEY_FILE`, `TVDB_API_KEY_FILE` and `FANART_API_KEY_FILE`, or a folder named by
  `TAG_KEYS_DIR`.
- Services are sent titles, years and IDs only. Sound and picture analysis happens on your
  Mac. The IMDb ratings download is for personal, non-commercial use.
- Markers: Tag compares the sound at the start and end of a season's episodes to find the
  shared theme, uses timing services as a fallback, and reads title and credit frames for
  what is left. Stylised titles, cold opens and credits over action can be missed. Check a
  few before relying on them. Existing marker files from other tools are kept. An episode in
  which nothing was found is asked about again at the timing services a week later, and is
  listened to and looked at again only when its video or a neighbouring episode changes.
- Linux: use Python 3.12 with Pillow, NumPy 2 and PyAV 17 (or micromamba with
  `environment.yml`), ffmpeg, Chromaprint's `fpcalc` and Tesseract with English data on your
  PATH, then use `run` directly and point your assistant at `tag/SKILL.md`.
- Tests need no keys:
  `PATH="$PWD/.runtime/env/bin:$PWD/.runtime/bin:$PATH" python3 -B -m unittest discover -s tests`
- `codex-stub.md` and `claude-stub.md` are the maintainer's own setup notes; `install.sh` writes
  your skill files.

## Credits and licence

The engine is derived from [Tag](https://github.com/dsnyder-cloud/tag) by David Snyder. A
personal side project, shared as-is under the MIT licence (see `LICENSE`). It is not affiliated
with fanart.tv, TMDB, TheTVDB or IMDb.

Intro times that Tag can't find by listening come from TheIntroDB (theintrodb.org) and IntroDB
(introdb.app); Tag sends them only a show's TheTVDB or IMDb id and the season and episode
numbers. This product uses the TMDB API but is not endorsed or certified by TMDB. Metadata and
artwork are also provided by TheTVDB (please consider supporting them) and fanart.tv.

