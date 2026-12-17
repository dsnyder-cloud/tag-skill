"""Tag's housekeeping and question actions: tidy, health, library, news and request.
Each takes the tag module as `t`. Everything here reads only, except tidy and request, which list what they
would do and act only with confirm=True."""
import collections
import datetime
import json
import os
from pathlib import Path
import re
import stat as stat_module
import time
import urllib.parse
import urllib.request

SUBTITLE_FILES = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".sup")
LANGUAGES = {"eng": ("en", "eng", "english"), "spa": ("es", "spa", "spanish"), "fre": ("fr", "fre", "fra", "french"),
             "ger": ("de", "ger", "deu", "german"), "nor": ("no", "nb", "nor", "nob", "norwegian"), "ita": ("it", "ita", "italian"),
             "por": ("pt", "por", "portuguese"), "dut": ("nl", "dut", "nld", "dutch"), "swe": ("sv", "swe", "swedish"),
             "dan": ("da", "dan", "danish"), "jpn": ("ja", "jpn", "japanese")}


def hidden(name):
    return name.startswith((".", "#", "@"))


def places(t, roots, target=None):
    """(library root, folder, media type, level) for every title folder and, for shows, each season folder."""
    t.check_roots(roots)
    for media, root in roots.items():
        root = Path(root)
        if target is not None:   # one title: go straight to it, never list the whole library
            title = Path(target)
            titles = [title] if title.parent == root and title.is_dir() and not title.is_symlink() else []
        else:
            titles = sorted((x for x in root.iterdir() if x.is_dir() and not x.is_symlink() and not hidden(x.name)), key=lambda x: x.name.casefold())
        for title in titles:
            yield root, title, media, "title"
            if media == "tv":
                for season in sorted(x for x in title.iterdir() if x.is_dir() and not x.is_symlink() and not hidden(x.name)):
                    yield root, season, media, "season"


def listing(t, folder):
    """(video names, other file names) in one folder; hidden names are left out."""
    videos, others = [], []
    try:
        for x in os.scandir(folder):
            if hidden(x.name) or not x.is_file(follow_symlinks=False):
                continue
            (videos if Path(x.name).suffix.lower() in t.e.VIDEO_EXTENSIONS else others).append(x.name)
    except OSError:
        pass
    return videos, others


def sidecar_stem(name):
    """The video name a sidecar belongs to, with its kind, or None if the file is not a per-video sidecar."""
    low = name.casefold()
    for ending, kind in (("-thumb.jpg", "picture"), (".nfo", "details"), (".edl", "markers")):
        if low.endswith(ending):
            return name[:-len(ending)], kind, name[-len(ending):]
    return None


def orphans(t, folder, media, level):
    """[(action, name, new name or None, kind)] for sidecars whose video is gone. action: carry (rename to the video
    that replaced it) or remove."""
    videos, others = listing(t, folder)
    stems = {Path(v).stem.casefold(): v for v in videos}
    have = {name.casefold() for name in others}
    out = []
    for name in others:
        if name.casefold() in ("movie.nfo", "tvshow.nfo", "season.nfo"):
            continue
        parts = sidecar_stem(name)
        if not parts or parts[0].casefold() in stems:
            continue
        stem, kind, ending = parts
        if media == "tv":
            if level != "season" and t.e.episode_numbers(name)[1] is None:
                continue   # not an episode's file
            numbers = t.e.episode_numbers(name)
            same = [v for v in videos if numbers[1] is not None and t.e.episode_numbers(v) == numbers]
        else:
            same = videos if len(videos) == 1 else []
        new = Path(same[0]).stem + ending if len(same) == 1 else None
        blocked = new is None or new.casefold() in have or (media == "movie" and kind == "details" and "movie.nfo" in have)
        if kind != "markers" and not blocked:   # markers are timed to one copy of the video, so they are made again
            out.append(("carry", name, new, kind))
            have.add(new.casefold())
        else:
            out.append(("remove", name, None, kind))
    return out


def tidy(t, roots, target=None, confirm=False):
    """Details, pictures and markers left behind when a video was replaced or deleted."""
    found = []
    for root, folder, media, level in places(t, roots, target):
        videos, _ = listing(t, folder)
        try:
            if any(time.time() - (folder / v).stat().st_mtime < 120 for v in videos):
                continue   # something is being imported here right now
        except OSError:
            continue
        found += [(root, folder, *row) for row in orphans(t, folder, media, level)]
    report = {"action": "tidy", "confirmed": bool(confirm), "carry_over": sum(1 for row in found if row[2] == "carry"),
              "remove": sum(1 for row in found if row[2] == "remove"),
              "by_kind": dict(collections.Counter(row[5] for row in found)),
              "examples": [{"do": row[2], "file": str(row[1] / row[3]), **({"to": row[4]} if row[4] else {})} for row in found[:15]],
              "failed": []}
    done = 0
    if confirm and found:
        log = t.STATE / ("tidied-" + time.strftime("%Y%m%dT%H%M%S") + ".log")
        with log.open("a") as lines:
            for root, folder, action, name, new, kind in found:
                if t.stop_requested():
                    report["stopped"] = "Stopped on request"
                    break
                try:
                    directory = t.e.open_movie_directory(root, folder)
                    try:
                        if not stat_module.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                            raise ValueError("Not a regular file")
                        if action == "carry":
                            try:
                                os.stat(new, dir_fd=directory, follow_symlinks=False)
                                raise ValueError("The new name is taken")
                            except FileNotFoundError:
                                os.rename(name, new, src_dir_fd=directory, dst_dir_fd=directory)
                        else:
                            os.unlink(name, dir_fd=directory)
                    finally:
                        os.close(directory)
                    done += 1
                    lines.write("%s\t%s%s\n" % (action, folder / name, "\t" + new if new else ""))
                except (OSError, ValueError, t.e.TagError) as err:
                    report["failed"].append([str(folder / name), str(err)])
        report["list"] = str(log)
    report["done"] = done
    if not confirm:
        report["note"] = ("Nothing was changed. carry_over files would be renamed to the video that replaced theirs; remove files "
                          "belong to no video and would be deleted for good. Run again with --confirm to do it.")
    report["summary"] = {"found": len(found), "done": done, "issues": len(report["failed"])}
    return report


def health(t, roots):
    """A read-only look for things that are wrong in the library folders."""
    checks = collections.OrderedDict((key, []) for key in (
        "empty_videos", "very_small_videos", "folders_without_videos", "movie_folders_with_several_videos", "samples_and_trailers",
        "episodes_in_the_wrong_season_folder", "several_episodes_in_one_file", "left_behind_sidecars", "unfinished_temporary_files",
        "possible_duplicate_titles", "in_sonarr_or_radarr_but_no_folder", "folders_unknown_to_sonarr_or_radarr"))
    names, counted = collections.defaultdict(list), {"titles": 0, "videos": 0}
    local = {"movie": {}, "tv": {}}
    for root, folder, media, level in places(t, roots):
        videos, others = listing(t, folder)
        if level == "title":
            counted["titles"] += 1
            local[media][folder.name.casefold()] = folder
            names[(media, re.sub(r"[^a-z0-9]+", "", folder.name.casefold()))].append(str(folder))
            has_seasons = media == "tv" and any(x.is_dir() for x in folder.iterdir() if not hidden(x.name))
            if not videos and not has_seasons:
                checks["folders_without_videos"].append(str(folder))
        real = []
        for name in videos:
            path = folder / name
            if re.search(r"(?i)(?:^|[ ._-])(sample|trailer)$", Path(name).stem):
                checks["samples_and_trailers"].append(str(path))
                continue
            real.append(name)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size == 0:
                checks["empty_videos"].append(str(path))
            elif size < 5 * 1024 * 1024:
                checks["very_small_videos"].append(str(path))
            if media == "tv":
                season = t.e.season_number(folder.name) if level == "season" else None
                numbers = t.e.episode_numbers(name)
                if season is not None and numbers[0] is not None and numbers[0] != season:
                    checks["episodes_in_the_wrong_season_folder"].append(str(path))
                if re.search(r"(?i)s\d+e\d+[- ._]*(?:e|-\d)\d+", Path(name).stem):
                    checks["several_episodes_in_one_file"].append(str(path))
        counted["videos"] += len(real)
        if media == "movie" and len(real) > 1:
            checks["movie_folders_with_several_videos"].append(str(folder))
        checks["left_behind_sidecars"] += [str(folder / row[1]) for row in orphans(t, folder, media, level)]
        try:
            checks["unfinished_temporary_files"] += [str(folder / x.name) for x in os.scandir(folder) if x.name.startswith(".tag-") and x.name.endswith(".tmp")]
        except OSError:
            pass
    checks["possible_duplicate_titles"] = [" = ".join(group) for group in names.values() if len(group) > 1]
    connected = t.managers()
    for name in connected:
        media, resource, _ = t.MANAGERS[name]
        if media not in roots:
            continue
        known = set()
        for item in t.manager_get(name, "/api/v3/" + resource):
            folder = Path(str(item.get("path") or "").replace("\\", "/")).name.casefold()
            known.add(folder)
            has = item.get("hasFile") if media == "movie" else (item.get("statistics") or {}).get("episodeFileCount")
            if has and folder not in local[media]:
                checks["in_sonarr_or_radarr_but_no_folder"].append("%s: %s" % (name, item.get("path")))
        checks["folders_unknown_to_sonarr_or_radarr"] += [str(path) for key, path in local[media].items() if key not in known]
    if not connected:
        checks.pop("in_sonarr_or_radarr_but_no_folder")
        checks.pop("folders_unknown_to_sonarr_or_radarr")
    return {"action": "health", "looked_at": counted,
            "findings": {key: {"count": len(rows), "examples": rows[:25]} for key, rows in checks.items()},
            "clean": [key for key, rows in checks.items() if not rows],
            "note": "Nothing was changed. Videos were not opened, so a damaged file that has a normal size is not found here. "
                    "left_behind_sidecars are what tidy deals with."}


def gigabytes(size):
    return round((size or 0) / 1e9, 1)


def epoch(text):
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def has_language(text, language):
    wanted = LANGUAGES.get(language, (language,))
    return any(part.strip().casefold() in wanted or part.strip().casefold() == language for part in str(text or "").split("/"))


def outside_subtitles(folder, stem, language):
    """True when a subtitle file for this video and language (or with no language in its name) lies beside it."""
    wanted = LANGUAGES.get(language, (language,))
    try:
        names = [x.name for x in os.scandir(folder)]
    except OSError:
        return False
    for name in names:
        low = name.casefold()
        if low.startswith(stem.casefold()) and low.endswith(SUBTITLE_FILES):
            tags = [p for p in low[len(stem):].split(".")[:-1] if p]
            if not tags or any(tag in wanted for tag in tags) or not any(len(tag) in (2, 3) and tag.isalpha() for tag in tags):
                return True
    return False


def library(t, about, days=30, language="eng", roots=None):
    """Answers about what is in the library, from what Sonarr and Radarr know. Read-only."""
    connected = t.managers()
    if not connected:
        return {"action": "library", "setup_required": "Connect Sonarr or Radarr first: ./run managers"}
    roots = roots or {}
    movies = t.manager_get("radarr", "/api/v3/movie") if "radarr" in connected else []
    shows = t.manager_get("sonarr", "/api/v3/series") if "sonarr" in connected else []
    owned = [m for m in movies if m.get("hasFile")]
    stats = lambda s: s.get("statistics") or {}
    report = {"action": "library", "about": about}
    def episode_files(show):
        return t.manager_get("sonarr", "/api/v3/episodefile?seriesId=%d" % show["id"]) if stats(show).get("episodeFileCount") else []
    def folder_for(kind, item):
        return Path(roots[kind]) / Path(str(item.get("path") or "").replace("\\", "/")).name if kind in roots else None
    if about == "summary":
        report.update(movies=len(owned), movies_wanted_but_missing=sum(1 for m in movies if m.get("monitored") and not m.get("hasFile")),
                      shows=len(shows), episodes=sum(stats(s).get("episodeFileCount") or 0 for s in shows),
                      movies_gb=gigabytes(sum(m.get("sizeOnDisk") or 0 for m in movies)),
                      shows_gb=gigabytes(sum(stats(s).get("sizeOnDisk") or 0 for s in shows)),
                      movies_in_4k=sum(1 for m in owned if ((m.get("movieFile") or {}).get("quality") or {}).get("quality", {}).get("resolution") == 2160))
    elif about == "4k":
        rows = []
        for m in owned:
            file = m.get("movieFile") or {}
            if (file.get("quality") or {}).get("quality", {}).get("resolution") == 2160:
                rows.append({"movie": m.get("title"), "year": m.get("year"), "hdr": (file.get("mediaInfo") or {}).get("videoDynamicRangeType") or None,
                             "gb": gigabytes(file.get("size"))})
        report["movies"] = sorted(rows, key=lambda r: str(r["movie"]).casefold())
        tv = []
        for s in shows:
            files = episode_files(s)
            count = sum(1 for f in files if (f.get("quality") or {}).get("quality", {}).get("resolution") == 2160)
            if count:
                tv.append({"show": s.get("title"), "episodes_in_4k": count, "episodes": len(files)})
        report["shows"] = tv
    elif about == "incomplete":
        report["shows"] = sorted(({"show": s.get("title"), "have": stats(s).get("episodeFileCount") or 0, "aired": stats(s).get("episodeCount") or 0,
                                   "missing": (stats(s).get("episodeCount") or 0) - (stats(s).get("episodeFileCount") or 0),
                                   "still_running": not s.get("ended")} for s in shows
                                  if (stats(s).get("episodeCount") or 0) > (stats(s).get("episodeFileCount") or 0)), key=lambda r: -r["missing"])
        report["movies"] = sorted(({"movie": m.get("title"), "year": m.get("year"), "released": bool(m.get("isAvailable"))}
                                   for m in movies if m.get("monitored") and not m.get("hasFile")), key=lambda r: (not r["released"], str(r["movie"]).casefold()))
        report["note"] = "Shows count the episodes that have aired and that Sonarr is asked to keep. Movies are the ones Radarr is asked to get."
    elif about == "recent":
        since = time.time() - max(1, min(int(days), 3650)) * 86400
        report["days"] = days
        report["movies"] = sorted(({"movie": m.get("title"), "year": m.get("year"), "added": time.strftime("%Y-%m-%d", time.localtime(epoch((m.get("movieFile") or {}).get("dateAdded"))))}
                                   for m in owned if epoch((m.get("movieFile") or {}).get("dateAdded")) >= since), key=lambda r: r["added"], reverse=True)
        counts = collections.Counter()
        for kind, path, at in t.manager_imports(since):
            if kind == "tv":
                counts[Path(str(path).replace("\\", "/")).name] += 1
        report["shows"] = [{"show": name, "episodes_imported": count} for name, count in counts.most_common()]
    elif about == "largest":
        rows = [{"title": m.get("title"), "type": "movie", "gb": gigabytes(m.get("sizeOnDisk"))} for m in owned]
        rows += [{"title": s.get("title"), "type": "show", "gb": gigabytes(stats(s).get("sizeOnDisk")), "episodes": stats(s).get("episodeFileCount")} for s in shows]
        report["largest"] = sorted(rows, key=lambda r: -r["gb"])[:40]
        report["total_gb"] = round(sum(r["gb"] for r in rows), 1)
    elif about == "collections":
        have = {m.get("tmdbId") for m in owned}
        rows = []
        for c in t.manager_get("radarr", "/api/v3/collection") if "radarr" in connected else []:
            parts = c.get("movies") or []
            mine = [p for p in parts if p.get("tmdbId") in have]
            missing = [p for p in parts if p.get("tmdbId") not in have]
            if mine and missing:
                rows.append({"collection": c.get("title"), "have": len(mine), "of": len(parts),
                             "missing": [{"movie": p.get("title"), "year": p.get("year"), "tmdb": p.get("tmdbId"),
                                          "released": p.get("status") == "released"} for p in sorted(missing, key=lambda p: p.get("year") or 0)]})
        report["collections"] = sorted(rows, key=lambda r: str(r["collection"]).casefold())
    elif about == "subtitles":
        report["language"] = language
        rows = []
        for m in owned:
            file = m.get("movieFile") or {}
            if has_language((file.get("mediaInfo") or {}).get("subtitles"), language):
                continue
            folder = folder_for("movie", m)
            if folder and outside_subtitles(folder, Path(str(file.get("relativePath") or "")).stem, language):
                continue
            rows.append({"movie": m.get("title"), "year": m.get("year")})
        report["movies_without"] = sorted(rows, key=lambda r: str(r["movie"]).casefold())
        tv = []
        for s in shows:
            files = episode_files(s)
            lacking = [f for f in files if not has_language((f.get("mediaInfo") or {}).get("subtitles"), language)]
            folder = folder_for("tv", s)
            if folder:
                lacking = [f for f in lacking if not outside_subtitles((folder / str(f.get("relativePath") or "")).parent,
                                                                       Path(str(f.get("relativePath") or "")).stem, language)]
            if lacking:
                tv.append({"show": s.get("title"), "episodes_without": len(lacking), "episodes": len(files)})
        report["shows_without"] = sorted(tv, key=lambda r: -r["episodes_without"])
        report["note"] = "Counts subtitles inside the video (as Sonarr and Radarr read them) and subtitle files beside it. Tag does not fetch subtitles."
    else:
        raise ValueError("Unknown subject")
    return report


def news(t, days=7):
    """What arrived and what Tag did in the last days. Read-only."""
    days = max(1, min(int(days), 365))
    since = time.time() - days * 86400
    report = {"action": "news", "days": days}
    if t.managers():
        arrived = collections.Counter()
        for kind, path, at in t.manager_imports(since):
            arrived[(kind, Path(str(path).replace("\\", "/")).name)] += 1
        report["arrived"] = {"movies": sorted(name for (kind, name), _ in arrived.items() if kind == "movie"),
                             "shows": [{"show": name, "episodes": count} for (kind, name), count in arrived.most_common() if kind == "tv"]}
    made, titles = collections.Counter(), collections.Counter()
    try:
        for line in (t.STATE / "journal.log").read_text().splitlines():
            at, _, path = line.partition("\t")
            if path and not path.startswith("#") and float(at) >= since:
                name = Path(path).name.casefold()
                kind = ("markers" if name.endswith(".edl") else "details" if name.endswith(".nfo") else "episode pictures" if name.endswith("-thumb.jpg")
                        else "clear logos" if name == "clearlogo.png" else "video thumbnails" if name.startswith(".") else "artwork")
                made[kind] += 1
                titles[path.split("/Season ")[0].rsplit("/", 1)[0] if "/Season " not in path else path.split("/Season ")[0]] += 1
    except (OSError, ValueError):
        pass
    report["tag_made"] = {"files": sum(made.values()), "by_kind": dict(made), "titles": len(titles),
                          "most": [{"folder": folder, "files": count} for folder, count in titles.most_common(10)]}
    removed = {}
    for log in sorted(t.STATE.glob("removed-*.log")) + sorted(t.STATE.glob("tidied-*.log")):
        try:
            if log.stat().st_mtime >= since:
                removed[log.name] = sum(1 for _ in log.open())
        except OSError:
            pass
    report["tag_removed_or_tidied"] = removed
    status = t.listen.status(t.STATE)
    report["listener"] = {"running": status["running"], "waiting": status["queue"], "recent": status["recent"]}
    report["note"] = "tag_made counts files Tag created since this record began (2026-12-17 for the first copy) and within the days asked for."
    return report


def manager_post(t, name, path, body):
    url, key = t.managers()[name]
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-Api-Key": key, "Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as answer:
        return json.loads(answer.read(16 * 1024 * 1024) or b"null")


def request(t, find=None, kind=None, tmdb=None, tvdb=None, profile=None, search=False, confirm=False):
    """Ask Sonarr or Radarr for a title: look it up, and with confirm add it or search for what is missing.
    This is the only place Tag changes anything in Sonarr or Radarr, and only with confirm."""
    name = "radarr" if (kind == "movie" or tmdb) else "sonarr"
    if name not in t.managers():
        return {"action": "request", "setup_required": "Connect %s first: ./run managers" % name.capitalize()}
    resource, id_field = ("movie", "tmdbId") if name == "radarr" else ("series", "tvdbId")
    lookup = lambda term: t.manager_get(name, "/api/v3/%s/lookup?%s" % (resource, urllib.parse.urlencode({"term": term})))
    profiles = t.manager_get(name, "/api/v3/qualityprofile")
    folders = [x.get("path") for x in t.manager_get(name, "/api/v3/rootfolder")]
    existing = t.manager_get(name, "/api/v3/" + resource)
    usual = collections.Counter(x.get("qualityProfileId") for x in existing).most_common(1)
    chosen = next((p for p in profiles if profile and str(p.get("name")).casefold() == profile.casefold()), None)
    if profile and not chosen:
        raise ValueError("Profiles are: " + ", ".join(str(p.get("name")) for p in profiles))
    chosen = chosen or next((p for p in profiles if usual and p.get("id") == usual[0][0]), profiles[0] if profiles else None)
    would = {"in": name, "folder": folders[0] if len(folders) == 1 else None, "quality_profile": chosen.get("name") if chosen else None,
             "quality_profiles": [p.get("name") for p in profiles]}
    report = {"action": "request", "confirmed": bool(confirm), "would_use": would}
    number = tmdb or tvdb
    if not number:
        if not find:
            raise ValueError("Give a name to look up, or a TMDB (movie) or TVDB (show) number")
        report["matches"] = [{"title": x.get("title"), "year": x.get("year"), ("tmdb" if name == "radarr" else "tvdb"): x.get(id_field),
                              "already_there": bool(x.get("id")), "network": x.get("network"), "about": str(x.get("overview") or "")[:160]}
                             for x in lookup(find)[:8]]
        report["note"] = "Nothing was changed. Ask the person which one, then run again with its number and, after their yes, --confirm."
        return report
    found = [x for x in lookup(("tmdb:" if name == "radarr" else "tvdb:") + str(int(number))) if x.get(id_field) == int(number)]
    if not found:
        raise ValueError("No title with that number")
    item = found[0]
    report["title"] = {"title": item.get("title"), "year": item.get("year"), "already_there": bool(item.get("id"))}
    if search:
        if not item.get("id"):
            raise ValueError("That title is not in %s yet; add it instead" % name.capitalize())
        command = {"name": "MoviesSearch", "movieIds": [item["id"]]} if name == "radarr" else {"name": "SeriesSearch", "seriesId": item["id"]}
        report["would_do"] = "search for what is missing of " + str(item.get("title"))
        if confirm:
            report["done"] = {"command": manager_post(t, name, "/api/v3/command", command).get("name")}
    else:
        if item.get("id"):
            report["note"] = "Already there. Use --search to look for what is missing."
            return report
        if not would["folder"] or not chosen:
            raise ValueError("%s has no single library folder or no quality profile to use" % name.capitalize())
        body = {**item, "rootFolderPath": would["folder"], "qualityProfileId": chosen["id"], "monitored": True}
        if name == "radarr":
            body["addOptions"] = {"searchForMovie": True}
            body.setdefault("minimumAvailability", "released")
        else:
            body["seasonFolder"] = True
            body["addOptions"] = {"monitor": "all", "searchForMissingEpisodes": True}
        report["would_do"] = "add %s (%s) to %s and start looking for it" % (item.get("title"), item.get("year"), name.capitalize())
        if confirm:
            made = manager_post(t, name, "/api/v3/" + resource, body)
            report["done"] = {"added": made.get("title"), "folder": made.get("path")}
    if not confirm:
        report["note"] = "Nothing was changed. Run again with --confirm only after the person says yes to exactly this."
    return report
