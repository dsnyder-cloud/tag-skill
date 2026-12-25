"""Keeping Sonarr, Radarr and SABnzbd working: does each app's Activity agree with what is really there?

`activity` reads; with confirm it applies three repairs that cannot lose anything, and one named download or
library file can be imported, rejected or fetched again. Everything goes through Sonarr's and Radarr's own API;
SABnzbd is only read (the managers tell it what to remove)."""
import collections
import datetime
import json
import math
from pathlib import Path, PurePosixPath
import re
import time
import urllib.error
import urllib.parse
import urllib.request

HOURS = 4
WAITING = ("downloading", "paused", "queued", "delay")
WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8",
         "nine": "9", "ten": "10", "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
         "viii": "8", "ix": "9", "x": "10"}
KINDS = {"sonarr": {"unknown": "includeUnknownSeriesItems", "ids": "episodeId", "search": lambda ids: {"name": "EpisodeSearch", "episodeIds": ids}},
         "radarr": {"unknown": "includeUnknownMovieItems", "ids": "movieId", "search": lambda ids: {"name": "MoviesSearch", "movieIds": ids}}}


def call(t, name, path, method="GET", body=None):
    url, key = t.managers()[name]
    request = urllib.request.Request(url + "/api/v3" + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Api-Key": key, "Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=120) as answer:
        raw = answer.read(64 * 1024 * 1024)
    return json.loads(raw) if raw.strip() else None


def take_out(t, name, ids, blocklist=False):
    """Remove entries from the app's Activity one at a time. Asked for several at once, the app refuses them all
    when a single one is no longer there, so each is asked for alone and one already gone (404) counts as removed."""
    for one in ids:
        try:
            call(t, name, "/queue/%s?removeFromClient=true&blocklist=%s&skipRedownload=true&changeCategory=false"
                 % (one, "true" if blocklist else "false"), "DELETE")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise


def norm(text, numbers=True):
    words = re.sub(r"[^a-z0-9]+", " ", str(text).lower().replace("&", " and ").replace("'", "")).split()
    words = [w for w in words if w not in ("a", "an", "the", "and", "part")]
    return " ".join(WORDS.get(w, w) if numbers else w for w in words)


def name_matches(name, release, title):
    """Does the release's own name say it is this title? The app's proposal is not proof: it comes from what
    was asked for, and an indexer sometimes returns a different film under the right ID."""
    names = [title.get("title") or "", title.get("originalTitle") or ""] + [a.get("title") or "" for a in title.get("alternateTitles") or ()]
    if name == "sonarr":
        names.append(re.sub(r"\s*\(\d{4}\)$", "", title.get("title") or ""))
        inside = " " + norm(release, False) + " "
        return any(norm(x, False) and " " + norm(x, False) + " " in inside for x in names)
    wanted = {norm(x) for x in names if x}
    # Releases often leave a subtitle off ("Jason Goes to Hell" for "Jason Goes to Hell: The Final Friday").
    # Two words or more, and the year must still agree, so "Alien" never stands for "Alien: Covenant".
    for x in names:
        head = re.split(r":| - ", x)[0]
        if head != x and len(norm(head).split()) >= 2:
            wanted.add(norm(head))
    for year in re.finditer(r"[. _(\[]+((?:19|20)\d{2})(?=[. _)\]]|$)", release):  # any year may be the release year
        if abs(int(year.group(1)) - int(title.get("year") or 0)) <= 1 and norm(release[:year.start()]) in wanted:
            return True
    return False


def owner(t, name, row):
    try:
        if name == "sonarr":
            return call(t, name, "/series/%d" % row["seriesId"]) if row.get("seriesId") else None
        return call(t, name, "/movie/%d" % row["movieId"]) if row.get("movieId") else None
    except OSError:
        return None


def in_library(t, name, rows):
    """True when every episode (or the movie) this download is for already has a file."""
    field, path = ("episodeId", "/episode/%d") if name == "sonarr" else ("movieId", "/movie/%d")
    items = [call(t, name, path % r[field]) for r in rows if r.get(field)]
    return bool(items) and len(items) == len(rows) and all(i.get("hasFile") for i in items)


def offered(t, name, download):
    """The videos the app sees in a download, without samples, and whether it proposes a title for each with no objection."""
    files = call(t, name, "/manualimport?downloadId=%s&filterExistingFiles=false" % urllib.parse.quote(download)) or []
    real = [f for f in files if not any("ample" in str(r.get("reason")) for r in f.get("rejections") or ())]
    sure = bool(real) and all(not f.get("rejections") and (f.get("series") and f.get("episodes") if name == "sonarr" else f.get("movie")) for f in real)
    return files, real, sure


def import_item(name, f, download):
    item = {"path": f["path"], "folderName": f.get("folderName"), "quality": f["quality"], "languages": f["languages"],
            "releaseGroup": f.get("releaseGroup"), "downloadId": download, "indexerFlags": f.get("indexerFlags", 0)}
    if name == "sonarr":
        item.update(seriesId=f["series"]["id"], episodeIds=[e["id"] for e in f["episodes"]], releaseType=f.get("releaseType", "singleEpisode"))
    else:
        item["movieId"] = f["movie"]["id"]
    return item


def year_named_episode(t, group, files, real, cache):
    """An episode's air year sometimes gets parsed as the series' premiere year.

    Only resolve a wholly unassigned, single-file download with the sole objection
    Unknown Series, an exact title/year/episode release and basename, one unique
    canonical series, a matching air year, and an episode not already in the library.
    Never override conflicting series/episode mappings or other rejections.
    """
    if len(group) != 1 or len(files) != 1 or len(real) != 1:
        return None
    row, f = group[0], real[0]
    if (row.get("seriesId") or row.get("episodeId") or f.get("series") or f.get("episodes")
            or not row.get("downloadId") or not f.get("quality") or not f.get("languages") or (f.get("size") or 0) <= 1024*1024
            or [r.get("reason") for r in f.get("rejections") or ()] != ["Unknown Series"]):
        return None
    release = row.get("title") or ""
    match = re.fullmatch(r"(.+?)[. _-]+((?:19|20)\d{2})[. _-]+S(\d{1,2})E(\d{1,3})[. _-].+", release, re.I)
    path = PurePosixPath(str(f.get("path") or ""))
    if not match or not path.is_absolute() or ".." in path.parts or path.stem.casefold() != release.casefold():
        return None
    title, year, season, episode = match.groups()
    # Strict punctuation normalization, not fuzzy/substring matching.
    canonical = lambda text: " ".join(re.findall(r"[a-z0-9]+", str(text).casefold()))
    if not canonical(title) or int(season) < 1 or int(episode) < 1:
        return None
    if "series" not in cache:
        cache["series"] = call(t, "sonarr", "/series") or []
    choices = [x for x in cache["series"] if canonical(x.get("title")) == canonical(title)]
    if len(choices) != 1:
        return None
    series = choices[0]
    if not series.get("id") or int(series.get("year") or 0) >= int(year):
        return None
    sid = series["id"]
    if sid not in cache:
        cache[sid] = call(t, "sonarr", "/episode?seriesId=%d" % sid) or []
    eps = [e for e in cache[sid] if e.get("seriesId") == sid and e.get("seasonNumber") == int(season)
           and e.get("episodeNumber") == int(episode)]
    if len(eps) != 1 or eps[0].get("hasFile") is not False or not eps[0].get("id") or str(eps[0].get("airDate") or "")[:4] != year:
        return None
    return import_item("sonarr", {**f, "series": series, "episodes": eps}, row["downloadId"])


def verified_season_pack(t, group, files, real, series, cache):
    """Recover only a season pack with exact show, season, and episode-title evidence.

    Sonarr sometimes rejects the remaining files of a partially imported season as
    not in the grabbed release despite assigning the correct episode IDs. Require
    every missing episode in the queue to be present once with that sole rejection.
    """
    if len(group) < 2 or len(real) != len(files) or not real or not series or not series.get("id"):
        return None
    sid = series["id"]
    row = group[0]
    did = row.get("downloadId")
    if not did or any(r.get("seriesId") != sid or not r.get("episodeId") or r.get("downloadId") != did
                      or r.get("status") != "completed" for r in group):
        return None
    release = row.get("title") or ""
    canonical = lambda text: re.sub(r"[^a-z0-9]", "", str(text).casefold())
    m = re.match(r"^(.+?)[. _-]+[\[(]?((?:19|20)\d{2})[\])]?[. _-]+S(\d{1,2})(?![E0-9])(?:[. _-]|$)",release,re.I)
    if not m or canonical(m[1]) != canonical(series.get("title")) or int(m[2]) != series.get("year"):
        return None
    season = int(m[3])
    if season < 1:
        return None
    if sid not in cache:
        cache[sid] = call(t, "sonarr", "/episode?seriesId=%d" % sid) or []
    episodes = {e["id"]:e for e in cache[sid] if e.get("id")}
    wanted = {r["episodeId"] for r in group}
    if len(wanted) != len(group) or any(i not in episodes or episodes[i].get("seriesId") != sid
              or episodes[i].get("seasonNumber") != season or episodes[i].get("hasFile") not in (True, False) for i in wanted):
        return None
    missing = {i for i in wanted if episodes[i]["hasFile"] is False}
    selected, seen = [], set()
    for f in real:
        proposed = f.get("episodes") or []
        if ((f.get("series") or {}).get("id") != sid or len(proposed) != 1
                or not f.get("quality") or not f.get("languages") or (f.get("size") or 0) <= 1024*1024):
            return None
        eid = proposed[0].get("id")
        if eid not in missing or eid in seen:
            return None
        e = episodes[eid]
        n = e.get("episodeNumber")
        if not isinstance(n,int) or n < 1:
            return None
        path = PurePosixPath(str(f.get("path") or ""))
        if not path.is_absolute() or ".." in path.parts:
            return None
        fm = re.fullmatch(r"(.+?)[. _-]+S(\d{1,2})E(\d{1,3})[. _-]+(.+)",path.stem,re.I)
        if not fm or canonical(fm[1]) != canonical(series.get("title")) or int(fm[2]) != season or int(fm[3]) != n:
            return None
        title = norm(e.get("title") or "",False)
        suffix = norm(fm[4],False)
        if not title or not (suffix == title or suffix.startswith(title+" ")):
            return None
        expected = "Episode %dx%02d was not found in the grabbed release: " % (season,n)
        # Match the exact manager-generated reason, not other objections.
        rejections = [r.get("reason") for r in f.get("rejections") or ()]
        if rejections != [expected+release]:
            return None
        selected.append(import_item("sonarr",f,did));seen.add(eid)
    return selected if seen == missing else None


def queue(t, name):
    rows = call(t, name, "/queue?pageSize=1000&%s=true" % KINDS[name]["unknown"])["records"]
    grouped = collections.defaultdict(list)
    for row in rows:
        grouped[row.get("downloadId") or "row-%s" % row["id"]].append(row)
    return rows, grouped


def messages(rows):
    return " ".join(m for r in rows for s in r.get("statusMessages") or () for m in [s.get("title") or "", *(s.get("messages") or ())]).strip()


def disk_reconciliation(t, item, rows, cache):
    """A completed Sonarr download may be moved into the library but not registered.
    Only a unique, settled, exact episode filename under the configured series root
    is enough to request a rescan. No file is modified or marked imported here.
    """
    if not item or not item.get("id") or not rows or not all(r.get("episodeId") for r in rows):
        return False
    series = item["id"]
    if series not in cache:
        try:
            root = (t.saved().get("roots") or {}).get("tv")
            if not root:
                return False
            t.check_roots({"tv": root})
            base = Path(root)
            folder = PurePosixPath(str(item.get("path") or "").replace("\\", "/").rstrip("/")).name
            if not folder or folder.startswith(".") or folder in (".", ".."):
                return False
            path = base / folder
            if not path.is_dir() or path.is_symlink() or path.resolve() != path:
                return False
            found = collections.Counter()
            for f in path.rglob("*"):
                if f.suffix.lower() not in (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm"):
                    continue
                if f.is_symlink() or f.resolve() != f or not f.is_file() or "sample" in f.stem.lower() or "trailer" in f.stem.lower():
                    continue
                st = f.stat()
                if st.st_size < 1024 * 1024 or time.time() - st.st_mtime < 120:
                    continue
                # Do not interpret resolutions, partial copies or ambiguous ranges.
                matches = re.findall(r"(?i)(?<![A-Za-z0-9])S(\d{1,3})[ ._-]?E(\d{1,4})(?!\d|E\d)", f.stem)
                if not matches:
                    matches = re.findall(r"(?i)(?<![A-Za-z0-9])(\d{1,2})x(\d{2,3})(?!\d|x\d)", f.stem)
                if len(matches) == 1:
                    found[tuple(map(int, matches[0]))] += 1
            cache[series] = found
        except (OSError, ValueError):
            return False
    found = cache[series]
    for row in rows:
        ep = call(t, "sonarr", "/episode/%d" % row["episodeId"])
        if ep.get("seriesId") != series or ep.get("seasonNumber") is None or ep.get("episodeNumber") is None:
            return False
        if not ep.get("hasFile") and found[(ep["seasonNumber"], ep["episodeNumber"])] != 1:
            return False
    return True


def schedule_rescan(t, candidates, fix):
    """One targeted series rescan at a time, never a library-wide rescan."""
    if not candidates or not fix:
        return None
    commands = call(t, "sonarr", "/command") or []
    if any(c.get("name") == "RescanSeries" and c.get("status") in ("queued", "started") for c in commands):
        return None
    series = next(iter(candidates))
    if any(c.get("name") == "RefreshSeries" and c.get("status") in ("queued", "started")
           and series in ((c.get("body") or {}).get("seriesIds") or []) for c in commands):
        return None
    command = call(t, "sonarr", "/command", "POST", {"name": "RescanSeries", "seriesId": series})
    return {"series_id": series, "command_id": (command or {}).get("id")}


def look(t, name, fix):
    out = {"left_over": [], "dead": [], "blocked_sure": [], "needs_attention": [], "rescan_pending": [], "retry_pending": []}
    status = call(t, name, "/system/status")
    out["version"], out["up_since"] = status.get("version"), status.get("startTime")
    out["health"] = [str(h.get("message"))[:200] for h in call(t, name, "/health") or ()]
    try:
        out["log_level"] = str(call(t, name, "/config/host").get("logLevel"))
    except (OSError, ValueError, AttributeError):
        out["log_level"] = None
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    locked, last, other = 0, None, collections.Counter()
    for page in (1, 2, 3):
        for line in call(t, name, "/log?page=%d&pageSize=100&sortKey=time&sortDirection=descending&level=warn" % page)["records"]:
            if str(line.get("time")) < since:
                continue
            if "database is locked" in str(line.get("message")):
                locked += 1
                last = max(last or "", str(line.get("time")))
            else:
                other[(line.get("logger"), str(line.get("message")).split("\n")[0][:90])] += 1
    out["database_locked_errors"] = locked
    if last:
        out["last_database_locked"] = last
    recent = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%S")
    out["database_locked_lately"] = bool(last and last >= recent)   # older ones were seen by an earlier check
    out["other_warnings"] = [{"count": n, "from": w[0], "message": w[1]} for w, n in other.most_common(8)]
    rows, grouped = queue(t, name)
    out["in_activity"] = len(rows)
    out["states"] = dict(collections.Counter("%s/%s" % (r.get("status"), r.get("trackedDownloadState")) for r in rows))
    remove = []
    disk_cache, rescans, match_cache, verified_matches = {}, {}, {}, []
    for download, group in grouped.items():
        first, said = group[0], messages(group)
        state, title = first.get("trackedDownloadState"), first.get("title")
        if first.get("status") == "completed" and state != "importing":
            try:
                have = in_library(t, name, group)
                files, real, sure = offered(t, name, download) if first.get("downloadId") else ([], [], False)
            except (OSError, ValueError) as err:
                # A slow manager is not a bad release. Recheck automatically.
                out["retry_pending"].append({"id": download, "release": title, "why": type(err).__name__})
                continue
            if have and not files:   # imported, but the record of it was never written
                out["left_over"].append(title)
                remove += [r["id"] for r in group]
            elif state == "importBlocked" or first.get("trackedDownloadStatus") == "warning":
                item = owner(t, name, first)
                named = bool(item) and state == "importBlocked" and name_matches(name, str(title), item)
                # Use confirmed filesystem evidence rather than forcing import or redownload
                # when the download was already moved but DB bookkeeping failed.
                if name == "sonarr" and not have and not files and item and name_matches(name, str(title), item):
                    try:
                        on_disk = disk_reconciliation(t, item, group, disk_cache)
                    except (OSError, ValueError):
                        out["retry_pending"].append({"id": download, "release": title, "why": "disk reconciliation unavailable"})
                        continue
                    if on_disk:
                        rescans[item["id"]] = item.get("title")
                        out["rescan_pending"].append({"id": download, "release": title, "series_id": item["id"], "episodes": len(group)})
                        continue
                if name == "sonarr" and not item and state == "importBlocked":
                    try:
                        match = year_named_episode(t, group, files, real, match_cache)
                    except (OSError, ValueError, KeyError, TypeError):
                        out["retry_pending"].append({"id": download, "release": title, "why": "episode matching unavailable"})
                        continue
                    if match:
                        verified_matches.append((download, title, [match]))
                        continue
                if name == "sonarr" and named and not sure and len(group) > 1:
                    try:
                        pack = verified_season_pack(t, group, files, real, item, match_cache)
                    except (OSError, ValueError, KeyError, TypeError):
                        out["retry_pending"].append({"id": download, "release": title, "why": "season pack verification unavailable"})
                        continue
                    if pack:
                        verified_matches.append((download, title, pack))
                        continue
                if named and sure:
                    if fix:
                        call(t, name, "/command", "POST", {"name": "ManualImport", "importMode": "auto", "files": [import_item(name, f, download) for f in real]})
                    out["blocked_sure"].append(title)
                else:
                    out["needs_attention"].append({"id": download, "release": title, "state": state, "why": said[:300], "videos": len(real),
                                                   "in_library": have, "matched_to": item and "%s (%s)" % (item.get("title"), item.get("year")),
                                                   "name_matches": named, "app_is_sure": sure})
        elif first.get("status") == "failed" and "wasn't grabbed by" in said:   # the app will never handle it
            out["dead"].append(title)
            remove += [r["id"] for r in group]
        elif first.get("trackedDownloadStatus") in ("warning", "error") and first.get("status") not in WAITING:
            out["needs_attention"].append({"id": download, "release": title, "state": "%s/%s" % (first.get("status"), state), "why": said[:300]})
    if verified_matches:
        counts = collections.Counter(m["episodeIds"][0] for _, _, matches in verified_matches for m in matches)
        safe = []
        for download, title, match in verified_matches:
            if any(counts[m["episodeIds"][0]] != 1 for m in match):
                out["needs_attention"].append({"id": download, "release": title, "why": "multiple releases match the same episode"})
            else:
                safe.append((download, title, match))
        if safe:
            active = rescans or any(str(c.get("status")).lower() in ("queued", "started")
                                    for c in call(t, name, "/command") or ())
            if active:
                out["retry_pending"].extend({"id": download, "release": title, "why": "waiting for manager work"}
                                            for download, title, _ in safe)
            else:
                if fix:
                    call(t, name, "/command", "POST", {"name": "ManualImport", "importMode": "auto",
                         "files": [m for _, _, matches in safe for m in matches]})
                out["blocked_sure"].extend(title for _, title, _ in safe)
    if name == "sonarr" and rescans:
        result = schedule_rescan(t, rescans, fix)
        if result:
            out["rescan_started"] = result
    if fix and remove:
        take_out(t, name, remove)
        call(t, name, "/command", "POST", {"name": "RefreshMonitoredDownloads"})
    return out


def find_download(t, download):
    for name in t.managers():
        rows, grouped = queue(t, name)
        if download in grouped:
            return name, grouped[download]
    raise ValueError("No download with that id is in Sonarr's or Radarr's Activity now")


def bring_in(t, download, confirm):
    name, rows = find_download(t, download)
    files, real, sure = offered(t, name, download)
    item = owner(t, name, rows[0])
    report = {"in": name, "release": rows[0].get("title"), "matched_to": item and "%s (%s)" % (item.get("title"), item.get("year")),
              "videos": [str(f.get("path")).rsplit("/", 1)[-1] for f in real]}
    if not sure:
        raise ValueError("%s does not offer a title for every video in that download without objection; import it in the app, or reject it" % name.capitalize())
    report["would_do"] = "import %d video(s) as %s" % (len(real), report["matched_to"])
    if confirm:
        call(t, name, "/command", "POST", {"name": "ManualImport", "importMode": "auto", "files": [import_item(name, f, download) for f in real]})
        report["done"] = "import started"
    return report


def reject(t, download, confirm):
    name, rows = find_download(t, download)
    ids = sorted({r[KINDS[name]["ids"]] for r in rows if r.get(KINDS[name]["ids"])})
    item = owner(t, name, rows[0])
    report = {"in": name, "release": rows[0].get("title"), "matched_to": item and "%s (%s)" % (item.get("title"), item.get("year")),
              "would_do": "remove this download and its files, never take this release again, and search again for the title"}
    if confirm:
        take_out(t, name, [r["id"] for r in rows], blocklist=True)
        if ids:
            call(t, name, "/command", "POST", KINDS[name]["search"](ids))
        report["done"] = "removed, blocklisted" + (", search started" if ids else "; no title to search for")
    return report


def library_file(t, path):
    """(manager, file record, title record) for a video in the library, matched by its title folder and name."""
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    folder = lambda x: str(x.get("path") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    for name in t.managers():
        for item in call(t, name, "/series" if name == "sonarr" else "/movie") or ():
            if folder(item) not in parts[:-1]:
                continue
            tail = "/".join(parts[max(i for i, part in enumerate(parts[:-1]) if part == folder(item)) + 1:])
            files = call(t, name, "/episodefile?seriesId=%d" % item["id"]) if name == "sonarr" else [item["movieFile"]] if item.get("movieFile") else []
            for f in files or ():
                if str(f.get("relativePath") or "").replace("\\", "/") == tail:
                    return name, f, item
    raise ValueError("Sonarr and Radarr know no library video at that path")


def fetch_again(t, path, confirm):
    name, f, item = library_file(t, path)
    episodes = call(t, name, "/episode?episodeFileId=%d" % f["id"]) if name == "sonarr" else []
    ids = [e["id"] for e in episodes] if name == "sonarr" else [item["id"]]
    report = {"in": name, "title": item.get("title"), "file": f.get("relativePath"), "size_gb": round((f.get("size") or 0) / 1e9, 2),
              "would_do": "DELETE this video from the library and search for another copy"}
    if confirm:
        call(t, name, "/%s/%d" % ("episodefile" if name == "sonarr" else "moviefile", f["id"]), "DELETE")
        if name == "sonarr":
            call(t, name, "/episode/monitor", "PUT", {"episodeIds": ids, "monitored": True})
        elif not item.get("monitored"):
            fresh = call(t, name, "/movie/%d" % item["id"])
            call(t, name, "/movie/%d" % item["id"], "PUT", {**fresh, "monitored": True})
        call(t, name, "/command", "POST", KINDS[name]["search"](ids))
        report["done"] = "deleted, search started"
    return report


def sabnzbd_metrics(queue):
    """Keep the two binary-GiB readings and the UI warning counter separate."""
    def gib(value):
        try:
            number = float(str(value))
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    try:
        warnings = int(str(queue.get("have_warnings")))
    except (TypeError, ValueError):
        warnings = None
    return {"incomplete_downloads_free_gib": gib(queue.get("diskspace1")),
            "completed_downloads_free_gib": gib(queue.get("diskspace2")),
            "warning_count": warnings if warnings is not None and warnings >= 0 else None}


def downloader(t):
    q = t.sabnzbd_get("queue", limit=1).get("queue") or {}
    out = {"status": q.get("status"), "paused": bool(q.get("paused")), "waiting": int(q.get("noofslots") or 0),
           **sabnzbd_metrics(q)}
    try:
        value = t.sabnzbd_get("get_config", section="misc", keyword="pause_on_post_processing")
        out["pauses_while_unpacking"] = bool(int(((value.get("config") or {}).get("misc") or {}).get("pause_on_post_processing") or 0))
    except (OSError, ValueError, AttributeError, TypeError):
        out["pauses_while_unpacking"] = None
    return out


def activity(t, confirm=False, import_id=None, reject_id=None, redownload=None):
    connected = t.managers()
    if not connected:
        return {"action": "activity", "setup_required": "Connect Sonarr and/or Radarr first: ./run managers"}
    report = {"action": "activity", "confirmed": bool(confirm)}
    if import_id or reject_id or redownload:
        report["one"] = bring_in(t, import_id, confirm) if import_id else reject(t, reject_id, confirm) if reject_id else fetch_again(t, redownload, confirm)
        if not confirm:
            report["note"] = "Nothing was changed. Run again with --confirm to do exactly this."
        return report
    advice = []
    for name in connected:
        try:
            part = report[name] = look(t, name, confirm)
        except (OSError, ValueError, KeyError, TypeError) as err:
            report[name] = {"problem": str(err)[:200].replace(connected[name][1], "<key>")}
            continue
        if part["database_locked_errors"]:
            advice.append("%s could not write to its database %d time(s) in the last %d hours (last at %s, started %s). Imports made meanwhile "
                          "can stay in Activity; see \"When imports keep getting stuck\"." % (name.capitalize(), part["database_locked_errors"], HOURS,
                                                                                               part.get("last_database_locked"), part.get("up_since")))
        if str(part.get("log_level")).lower() in ("debug", "trace"):
            advice.append("%s logs at %s level, which keeps it writing to its database; Info is the usual setting." % (name.capitalize(), part["log_level"]))
    if t.sabnzbd():
        try:
            report["sabnzbd"] = downloader(t)
            if report["sabnzbd"]["pauses_while_unpacking"] is False and any(report.get(n, {}).get("database_locked_errors") for n in connected):
                advice.append("SABnzbd keeps downloading while it unpacks; pausing during unpacking eases the load on the disks.")
        except (OSError, ValueError, KeyError, TypeError) as err:
            report["sabnzbd"] = {"problem": str(err)[:200].replace(t.sabnzbd()[1], "<key>")}
    repaired = sum(len(report[n].get(k) or ()) for n in connected for k in ("left_over", "dead", "blocked_sure"))
    report["repairs"] = repaired
    report["needs_attention"] = any(report[n].get("needs_attention") or report[n].get("health") or report[n].get("problem")
                                    or report[n].get("database_locked_lately") or report[n].get("rescan_pending") or report[n].get("retry_pending") for n in connected) or "problem" in (report.get("sabnzbd") or {})
    if advice:
        report["advice"] = advice
    report["note"] = ("left_over (already in the library), dead (the app will never handle them) and blocked_sure (import blocked, but the release name is the title) "
                      + ("were repaired." if confirm else "are what --confirm would repair; nothing was changed.")
                      + " needs_attention entries are left for a person or an assistant to judge.")
    return report
