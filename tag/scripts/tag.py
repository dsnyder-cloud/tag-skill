"""Tag command. One-shot, with no preselected media path; the only long-running part is the optional `listen` action."""
import argparse
import concurrent.futures
import contextlib
import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import subprocess
import time
import urllib.parse
import urllib.request
from xml.etree import ElementTree as ET

from PIL import Image
import engine as e
import care
import inbox
import listen
import mend
import more
import photos
import extra_nfo
from media_paths import skip_extra_media
import trailers
import visual

BASE = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("TAG_STATE_DIR") or BASE / ".state")   # the override is for tests
CONFIG = STATE / "local.json"
MAIN_LOCK = None   # the open lock file while this run holds the library; markers and trailers never work under it
LANE = None        # the open markers-lane lock once this run has stepped aside to make markers
TRAILER_LANE = None
KIND = ""       # which progress file this run writes: "" (the main run), "-priority" or "-markers"
SIDE = False   # True in a priority run that works beside a full run: its own progress file, and it leaves the shared scan memory alone
MODES = ("audit", "fill", "logos", "markers", "complete", "enrich")
TOOLS = ("ffmpeg", "ffprobe", "fpcalc")
TRAILER_TOOLS = ("yt-dlp", "node")   # only for the optional trailer downloads


def check_roots(roots):
    if not roots or set(roots) - {"movie", "tv"}:
        raise ValueError("Specify at least one movie or TV parent folder")
    seen = []
    for value in roots.values():
        p = Path(value)
        if not p.is_absolute() or p.resolve() != p or not p.is_dir() or p == Path(p.anchor):
            raise ValueError(f"Unavailable or indirect library path: {p}")
        if p.parts[1] == "Volumes" and (len(p.parts) < 4 or not os.path.ismount(Path("/Volumes") / p.parts[2])):
            raise ValueError(f"Check the mounted volume for {p}")
        for other in [BASE, STATE, *seen]:
            if p.is_relative_to(other) or other.is_relative_to(p):
                raise ValueError("Library folders must be separate from one another and Tag")
        seen.append(p)


MANAGERS = {"sonarr": ("tv", "series", "includeSeries"), "radarr": ("movie", "movie", "includeMovie")}


def saved():
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def managers():
    """{name: (address, key)} for Sonarr and Radarr when the person connected them. Tag reads from them; only request and
    activity change anything there, and only with --confirm."""
    keys = os.environ.get("TAG_KEYS_DIR")
    out = {}
    for name in MANAGERS:
        url = str((saved().get("managers") or {}).get(name) or "").rstrip("/")
        key = e.read_secret(str(Path(keys) / (name + "_api_key"))) if keys and url else ""
        if url and key:
            out[name] = (url, key)
    return out


def manager_get(name, path, *, timeout=30):
    url, key = managers()[name]
    request = urllib.request.Request(url + path, headers={"X-Api-Key": key, "Accept": "application/json"}, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        return json.loads(answer.read(64 * 1024 * 1024))


def manager_imports(since):
    """[(tv or movie, the manager's title folder, time)] for files imported since the given time."""
    stamp = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for name in managers():
        kind, field, include = MANAGERS[name]
        query = urllib.parse.urlencode({"date": stamp, "eventType": "downloadFolderImported", include: "true"})
        for row in manager_get(name, "/api/v3/history/since?" + query):
            path = (row.get(field) or {}).get("path") if isinstance(row, dict) else None
            if path and row.get("eventType") == "downloadFolderImported":
                try:
                    at = datetime.datetime.fromisoformat(str(row.get("date")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    at = time.time()
                out.append((kind, path, at))
    return out


def sabnzbd():
    """(address, key) for SABnzbd when the person connected it, else None. Tag only reads from it."""
    keys = os.environ.get("TAG_KEYS_DIR")
    url = str((saved().get("managers") or {}).get("sabnzbd") or "").rstrip("/")
    key = e.read_secret(str(Path(keys) / "sabnzbd_api_key")) if keys and url else ""
    return (url, key) if url and key else None


def sabnzbd_get(mode, *, timeout=30, **query):
    if mode not in ("queue", "history", "version", "get_config"):  # reading only
        raise ValueError("Tag only reads from SABnzbd")
    url, key = sabnzbd()
    query = urllib.parse.urlencode({"mode": mode, "output": "json", "apikey": key, **query})
    with urllib.request.urlopen(urllib.request.Request(url + "/api?" + query, method="GET"), timeout=timeout) as answer:
        return json.loads(answer.read(64 * 1024 * 1024))


def downloads(days=2, now=None):
    """What is downloading now and what finished or failed in the last days. Read-only."""
    now = now or time.time()
    days = max(1, min(int(days), 90))
    since = now - days * 86400
    stamp = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    local = lambda at: time.strftime("%Y-%m-%d %H:%M", time.localtime(at))
    def epoch(text):
        try:
            return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return now
    connected = managers()
    report = {"action": "downloads", "days": days, "now": [], "imported": [], "failed": []}
    for name in connected:
        kind, field, include = MANAGERS[name]
        def what(row):
            title = (row.get(field) or {}).get("title")
            episode = row.get("episode") or {}
            if episode.get("seasonNumber") is not None:
                title = "%s S%02dE%02d" % (title, episode["seasonNumber"], episode.get("episodeNumber") or 0)
            return title or row.get("sourceTitle") or row.get("title")
        extra = "&includeEpisode=true" if name == "sonarr" else ""
        queue = manager_get(name, "/api/v3/queue?pageSize=200&" + include + "=true" + extra)
        for row in queue.get("records") or []:
            size, left = row.get("size") or 0, row.get("sizeleft") or 0
            report["now"].append({"what": what(row), "from": name, "status": row.get("trackedDownloadState") or row.get("status"),
                                  "percent": round(100 * (size - left) / size) if size else None, "time_left": row.get("timeleft"),
                                  "client": row.get("downloadClient"), "problem": row.get("errorMessage") or None})
        for row in manager_get(name, "/api/v3/history/since?" + urllib.parse.urlencode({"date": stamp, include: "true"}) + extra):
            event = row.get("eventType")
            if event in ("downloadFolderImported", "downloadFailed"):
                data = row.get("data") or {}
                entry = {"when": local(epoch(row.get("date"))), "what": what(row), "from": name, "client": data.get("downloadClientName") or data.get("downloadClient")}
                if event == "downloadFailed":
                    entry["reason"] = data.get("message")
                    entry["release"] = row.get("sourceTitle")
                report["imported" if event == "downloadFolderImported" else "failed"].append(entry)
    if sabnzbd():
        queue = sabnzbd_get("queue", limit=200).get("queue") or {}
        report["sabnzbd"] = {"status": queue.get("status"), "paused": bool(queue.get("paused")), "speed_mb_per_second": round(float(queue.get("kbpersec") or 0) / 1024, 1),
                             "left": queue.get("sizeleft"), "time_left": queue.get("timeleft"), "in_queue": queue.get("noofslots"),
                             **mend.sabnzbd_metrics(queue),
                             "queue": [{"name": x.get("filename"), "status": x.get("status"), "percent": x.get("percentage"), "time_left": x.get("timeleft"),
                                        "category": x.get("cat")} for x in queue.get("slots") or []]}
        history = sabnzbd_get("history", limit=500).get("history") or {}
        report["sabnzbd"]["downloaded"] = {"today": history.get("day_size"), "this_week": history.get("week_size"),
                                           "this_month": history.get("month_size"), "all_time": history.get("total_size")}
        recent = [x for x in history.get("slots") or [] if (x.get("completed") or 0) >= since]
        report["sabnzbd"]["finished"] = sum(1 for x in recent if x.get("status") == "Completed")
        report["sabnzbd"]["failed"] = [{"when": local(x.get("completed") or now), "name": x.get("name"), "reason": x.get("fail_message"),
                                        "category": x.get("category")} for x in recent if x.get("status") == "Failed"]
    for key in ("imported", "failed"):
        report[key].sort(key=lambda row: row["when"], reverse=True)
        report[key + "_count"] = len(report[key])
        report[key] = report[key][:60]   # the newest; the count says how many there were
    if not connected and not sabnzbd():
        report["setup_required"] = "Connect Sonarr, Radarr or SABnzbd first: ./run managers"
    report["note"] = "now, imported and failed come from Sonarr and Radarr (every download client they use); the sabnzbd part is SABnzbd itself."
    return report


def upcoming(days=7, now=None):
    """What Sonarr and Radarr expect from today (local time) for the given number of days. Read-only."""
    now = now or datetime.datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + datetime.timedelta(days=max(1, min(int(days), 366)))
    stamp = lambda d: d.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    when = lambda text: datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(now.tzinfo)
    connected = managers()
    report = {"action": "upcoming", "from": start.strftime("%Y-%m-%d"), "to": (end - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
              "note": "Only titles that are in Sonarr or Radarr. Times are this computer's local time."}
    query = urllib.parse.urlencode({"start": stamp(start), "end": stamp(end)})
    if "sonarr" in connected:
        rows = []
        for x in manager_get("sonarr", "/api/v3/calendar?" + query + "&includeSeries=true"):
            try:
                at = when(x["airDateUtc"])
            except (KeyError, ValueError):
                continue
            if not start <= at < end:
                continue
            series = x.get("series") or {}
            rows.append({"when": at.strftime("%Y-%m-%d %H:%M"), "day": at.strftime("%A"), "show": series.get("title"),
                         "episode": "S%02dE%02d" % (x.get("seasonNumber") or 0, x.get("episodeNumber") or 0), "title": x.get("title"),
                         "network": series.get("network"), "in_library": bool(x.get("hasFile")), "monitored": bool(x.get("monitored"))})
        report["tv"] = sorted(rows, key=lambda r: r["when"])
    if "radarr" in connected:
        rows = []
        for x in manager_get("radarr", "/api/v3/calendar?" + query):
            dates = {}
            for label, field in (("cinemas", "inCinemas"), ("digital", "digitalRelease"), ("disc", "physicalRelease")):
                try:
                    day = when(x[field])
                except (KeyError, ValueError):
                    continue
                if start <= day < end:
                    dates[label] = day.strftime("%Y-%m-%d")
            if dates:
                rows.append({"movie": x.get("title"), "year": x.get("year"), "releases": dates,
                             "in_library": bool(x.get("hasFile")), "monitored": bool(x.get("monitored"))})
        report["movies"] = sorted(rows, key=lambda r: min(r["releases"].values()))
    if not connected:
        report["setup_required"] = "Connect Sonarr or Radarr first: ./run managers"
    return report


def managers_report():
    config = saved().get("managers") or {}
    keys = os.environ.get("TAG_KEYS_DIR") or ""
    connected = managers()
    out = {}
    for name in MANAGERS:
        row = out[name] = {"address": config.get(name) or None, "key_file": str(Path(keys) / (name + "_api_key")) if keys else None,
                           "key_found": name in connected or bool(keys and e.read_secret(str(Path(keys) / (name + "_api_key"))))}
        if name in connected:
            try:
                row["version"] = manager_get(name, "/api/v3/system/status").get("version")
                row["folders"] = [x.get("path") for x in manager_get(name, "/api/v3/rootfolder")]
                row["titles"] = len(manager_get(name, "/api/v3/" + MANAGERS[name][1]))
                row["connected"] = True
            except (OSError, ValueError, AttributeError) as err:
                row["connected"] = False
                row["problem"] = str(err)[:160]
        else:
            row["connected"] = False
    row = out["sabnzbd"] = {"address": config.get("sabnzbd") or None, "key_file": str(Path(keys) / "sabnzbd_api_key") if keys else None,
                            "key_found": bool(keys and e.read_secret(str(Path(keys) / "sabnzbd_api_key"))), "connected": False}
    if sabnzbd():
        try:
            row["version"] = sabnzbd_get("queue", limit=1)["queue"]["version"]
            row["connected"] = True
        except (OSError, ValueError, KeyError, TypeError) as err:
            row["problem"] = str(err)[:160].replace(sabnzbd()[1], "<key>")
    return out


def setup_report():
    """What the first-run interview has and has not settled. Read-only."""
    config = saved()
    keys = os.environ.get("TAG_KEYS_DIR") or ""
    s = services()
    done = bool(config.get("interviewed"))
    topics = {"folders": bool(config.get("roots")), "default_action": bool(config.get("default")), "kinds": "skip" in config, "trailers": "extras" in config,
              "thumbnail_folders": "thumb_folders" in config, "sonarr_radarr": "managers" in config,
              "app_upkeep": "upkeep" in (config.get("auto") or {}) or ("managers" in config and not config.get("managers")),
              "keys": all(bool(s.key(k)) for k in e.KEY_NAMES)}
    return {"first_run": not config, "interviewed": done,
            "still_to_ask": [] if done else [name for name, settled in topics.items() if not settled],
            "saved": {"folders": config.get("roots") or {}, "default_action": config.get("default"),
                      "kinds_off": config.get("skip") or [], "optional_kinds_on": config.get("extras") or [], "thumbnail_folders": config.get("thumb_folders") or [],
                      "sonarr_radarr": config.get("managers") or {},
                      "app_upkeep": {k: bool((config.get("auto") or {}).get(k)) for k in ("upkeep", "replace_problems")}},
            "keys_folder": keys, "keys_found": {**{k: bool(s.key(k)) for k in e.KEY_NAMES},
                                                **{name: bool(keys and e.read_secret(str(Path(keys) / (name + "_api_key")))) for name in (*MANAGERS, "sabnzbd")}},
            "tools": {t: bool(shutil.which(t)) for t in TOOLS}, "trailer_tools": {t: bool(shutil.which(t)) for t in TRAILER_TOOLS},
            "listener": listen.status(STATE)}


LISTENER_PLIST = Path.home() / "Library" / "LaunchAgents" / "cloud.tag-skill.listener.plist"


def wake_listener(start=None):
    """A plain run starts a listener the person set up that is not running, unless they paused it. Returns a line to show, or None."""
    paused = STATE / "listener-paused"
    if sys.platform != "darwin" or not LISTENER_PLIST.exists() or listen.status(STATE).get("running"):
        return None
    if paused.exists():
        return "paused by the person since %s; left alone. Start it with: ./listener-mac.sh start" % paused.read_text().strip()
    start = start or (lambda: subprocess.run([str(BASE / "listener-mac.sh"), "start"], capture_output=True, text=True, timeout=60))
    try:
        done = start()
    except (OSError, subprocess.SubprocessError) as err:
        return "was not running and could not be started (%s). Start it with: ./listener-mac.sh start" % str(err)[:100]
    if done.returncode:
        return "was not running and could not be started (%s). Start it with: ./listener-mac.sh start" % (done.stderr or done.stdout).strip()[-120:]
    return "was not running; started"


def save_config(config):
    temp = CONFIG.with_suffix(".new")
    temp.write_text(json.dumps(config, indent=2) + "\n")
    temp.replace(CONFIG)


def services():
    s = e.Services()
    keys = os.environ.get("TAG_KEYS_DIR")
    if keys:
        for name in e.KEY_NAMES:
            s.key_files[name] = s.key_files[name] or str(Path(keys) / (name + "_api_key"))
    for name, (url, key) in managers().items():  # they already know each title's database ID
        setattr(s, name + "_url", url)
        setattr(s, name + "_key", key)
    return s


def logo_bytes(data):
    e.validate_png(data)
    with Image.open(io.BytesIO(data)) as src:
        if src.width * src.height > 24000000 or getattr(src, "is_animated", False):
            raise ValueError("Oversized or animated logo")
        image = src.convert("RGBA")
    alpha = image.getchannel("A")
    lo, hi = alpha.getextrema()
    if lo > 5 or hi < 150 or sum(alpha.histogram()[128:]) < 100:
        raise ValueError("Missing visible lettering or transparency")
    image.putalpha(alpha.point(lambda x: 0 if x < 35 else x))
    box = image.getchannel("A").getbbox()
    image = image.crop(box)
    scale = min(774 / image.width, 288 / image.height)
    image = image.resize((max(1,round(image.width*scale)),max(1,round(image.height*scale))), Image.Resampling.LANCZOS)
    out = Image.new("RGBA", (800,310))
    out.alpha_composite(image, ((800-image.width)//2,(310-image.height)//2))
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


REPLACE_FILES = {"poster": "poster.jpg", "fanart": "fanart.jpg", "banner": "banner.jpg", "logo": "clearlogo.png"}


def art_bytes(data):
    """A picture the person supplied, as the JPEG Tag stores for posters, backgrounds and banners."""
    with Image.open(io.BytesIO(data)) as src:
        if src.width * src.height > 60000000 or getattr(src, "is_animated", False):
            raise ValueError("Oversized or animated picture")
        if src.format == "JPEG":
            return data
        out = io.BytesIO()
        src.convert("RGB").save(out, "JPEG", quality=92)
        return out.getvalue()


def save_logo(app, m, data):
    root, folder = app.show_dir(m)
    data = logo_bytes(data)
    if e.install_logo(root, m["folder"], app.data_dir, m["id"], data):
        if (folder/"clearlogo.png").read_bytes() != data:
            raise ValueError("Logo readback mismatch")
        return True
    return False


def logo(app, m, row):
    s = app.services
    identity, _ = app.resolve(m)
    fallback = None
    for source in ("fanart.tv", "TMDB"):
        try:
            if source == "fanart.tv":
                candidates = [c["url"] for c in s.artwork(identity, m["media_type"])
                              if e.norm_lang(c["lang"]) in ("en","")]
            else:
                items = s.tmdb_images(identity, m["media_type"], m.get("tmdb_id")).get("logos") or []
                candidates = ["https://image.tmdb.org/t/p/original"+i["file_path"]
                    for i in sorted(items,key=lambda i:(i.get("iso_639_1")!="en", -e.number(i.get("width"))))
                    if i.get("iso_639_1") in ("en",None,"") and re.fullmatch(r"/[\w.-]+\.png",i.get("file_path") or "")]
            for url in candidates[:6]:
                try:
                    data = s.download(url) if source=="fanart.tv" else s.request(url, allowed={"image.tmdb.org"})
                    logo_bytes(data)
                    # Providers file alternate release titles under the same language. Read the lettering first.
                    verdict, read = visual.logo_verdict(data, m.get("title") or Path(row["path"]).name)
                    if verdict == "mismatch":
                        row.setdefault("logo_rejected",[]).append({"source":source,"read":read[:80]})
                        continue
                    if verdict == "unknown" and visual.reader():
                        fallback = fallback or (source, data)
                        continue
                    row["logo"] = source if save_logo(app,m,data) else "preserved"
                    return
                except (e.TagError, ValueError, OSError) as err:
                    row["issues"].append(source+" logo: "+str(err))
        except e.TagError as err:
            if err.status != 404:
                row["issues"].append(source+": "+str(err))
    if fallback:
        try:
            row["logo"] = fallback[0] if save_logo(app,m,fallback[1]) else "preserved"
            row["logo_check"] = "lettering not confirmed"
            return
        except (e.TagError, ValueError, OSError) as err:
            row["issues"].append(fallback[0]+" logo: "+str(err))
    row["logo"] = "review provider failure" if row["issues"] else "needs artwork"
    row["references"] = [str(row_path) for name in ("poster.jpg","banner.jpg","fanart.jpg")
        if (row_path:=Path(row["path"])/name).is_file() and not row_path.is_symlink()]


def tag_edl_lines(path):
    """How many lines an .edl has if it is exactly in the form Tag writes (start, end, action 3), else 0."""
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            return 0
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    lines = text.splitlines()
    return len(lines) if text.endswith("\n") and 0 < len(lines) <= 2 and all(re.fullmatch(r"\d+\.\d{2}\t\d+\.\d{2}\t3", x) for x in lines) else 0


class Library(e.App):
    art_rejected = {}
    adopt_edl = False

    def edl_is_ours(self, path, state):
        if e.App.edl_is_ours(path, state):
            return True
        # With adopt_edl, an .edl in Tag's own form that this copy has no record of writing (the Tag app made it) counts as Tag's.
        return bool(self.adopt_edl and (not state or state.get("written") is None) and tag_edl_lines(path))

    def intro_work(self, video, now):
        need = super().intro_work(video, now)
        if need is None and self.adopt_edl:
            state = self.intro_get(video)
            edl = video.with_suffix(".edl")
            try:
                replaced = bool(state) and state.get("version") != self.video_version(video)
            except OSError:
                return None
            if not state and tag_edl_lines(edl) == 1:
                return {"intro": True, "credits": True}   # the app's early files hold the intro only
            if replaced and state.get("written") and e.file_version(edl) and e.App.edl_is_ours(edl, state):
                return {"intro": True, "credits": True}   # Tag's markers for a copy of the video that has been replaced
        return need

    def visual_fallback(self,video,state,need,show,info,hint):
        duration=state["duration"]
        for kind in ("intro","credits"):
            if not need.get(kind):
                continue
            try:
                if kind=="intro":
                    match=visual.detect_intro(video,duration,show.get("title",""),
                                              info.get("title",""),hint)
                    if match and e.sane_intro(*match):
                        state.update(state="marked",source="visual",start=match[0],end=match[1])
                        need["intro"]=False
                else:
                    start=e.sane_credits(visual.detect_credits(video,duration),duration)
                    if start is not None:
                        state["credits"]={"state":"marked","source":"visual","start":start}
                        need["credits"]=False
            except (OSError,ValueError,subprocess.SubprocessError) as err:
                self.visual_errors.append(f"{video.name} {kind}: {type(err).__name__}")
                continue

    def load_settings(self):
        return {}

    def manager_arrivals(self, now=None):
        pass

    def details_open(self,root,folder,name,tag,now):
        p = Path(root)/folder/name
        if not self.enrich and p not in self.created:
            return None
        opened = super().details_open(root,folder,name,tag,now)
        if opened and (self.enrich or self.created[p] == hashlib.sha256(opened[0].encode()).digest()):
            return opened

    def details_write(self,movie,root,folder,name,tag,opened,details,label,now):
        # SMB can finalize a timestamp after close. Only retry an identical input.
        try:
            return super().details_write(movie,root,folder,name,tag,opened,details,label,now)
        except e.TagError as exc:
            if exc.status != 409 or Path(root)/folder/name not in self.created:
                raise
            fresh = self.details_open(root,folder,name,tag,now)
            if not fresh or fresh[0] != opened[0]:
                raise
            return super().details_write(movie,root,folder,name,tag,fresh,details,label,now)

    def prefer_imdb(self, details):
        imdb = details.get("uniqueid:imdb")
        if imdb and self.services.imdb_ready():
            fresh = self.services.imdb_rating(imdb)
            if fresh:
                details["rating"] = list(fresh) + [r for r in (details.get("rating") or []) if r.get("name") != "imdb"]
        return details

    def movie_details(self,*a,**kw):
        return self.prefer_imdb(super().movie_details(*a,**kw))

    def show_details(self,*a,**kw):
        return self.prefer_imdb(super().show_details(*a,**kw))

    def season_videos(self,*args):
        later=getattr(self,"unsettled",())   # episodes still being copied in: left for the next run
        return [p for p in super().season_videos(*args) if usable(p) and p not in later]

    def auto_art(self, movie_id, kind, season=None, episode=None):
        """Banners carry lettering. Providers also file sister shows and alternate titles, so read them first."""
        if kind=="fanart":
            found=super().auto_art(movie_id, kind, season, episode)
            if found is not False:
                return found
            # No provider has a background (rare). A plain one that says so keeps the title visible in players
            # that hide titles without one; it is replaced when a real picture turns up.
            if not self.save_art(movie_id, kind, visual.stand_in_fanart(), create_only=True):
                return "exists"
            movie=self.get(movie_id)
            stand_ins({str(self.item_root(movie)/movie["folder"]):time.time()})
            return True
        if kind not in ("banner","season-banner") or not visual.reader():
            return super().auto_art(movie_id, kind, season, episode)
        movie = self.get(movie_id)
        root, folder, name = self.art_target(movie, kind, season, episode)
        candidates = [] if e.file_version(root/folder/name) else self.art_options(movie_id, kind, season, episode)["candidates"][:6]
        if not candidates:
            return super().auto_art(movie_id, kind, season, episode)
        fallback = None
        for candidate in candidates:
            data = self.services.download_fanart(candidate["url"])
            rank, read = visual.banner_rank(data, movie.get("title") or "")
            if rank == 0:
                fallback = data
                break
            if rank == 1:
                fallback = fallback or data
            else:
                self.art_rejected.setdefault(movie_id, []).append({"kind": kind, "read": read[:80]})
        if not fallback:
            return False
        return True if self.save_art(movie_id, kind, fallback, season, episode, create_only=True) else "exists"

    def by_seasons(self, m):
        """Several series share the exact name: only one may contain every season found in the folder."""
        _, show = self.show_dir(m)
        local = {n for n in self.season_dirs(show) if n > 0}
        local |= {n for p in show.iterdir() if usable(p) and (n:=e.episode_numbers(p.name)[0])}
        same = [r for r in self.services.matches(m) if e.normalized(r["title"]) == e.normalized(m["title"])
                and (not m.get("year") or r.get("year") == m["year"])]
        if not local or len(same) < 2:
            return None
        fits = []
        for r in same[:6]:
            seasons = self.services.tvdb_series(r["tvdb_id"]).get("seasons") or []
            official = {e.number(x.get("number"), -1) for x in seasons if isinstance(x, dict)
                        and ((x.get("type") or {}).get("type") or "official") == "official"}
            if local <= official:
                fits.append(r["tvdb_id"])
        return (fits[0], "seasons") if len(fits) == 1 else None

    def resolve(self, m):
        if m["id"] in self.resolved:
            return self.resolved[m["id"]]
        try:
            value = super().resolve(m)
        except e.TagError as err:
            value = self.by_seasons(m) if err.status == 422 and m.get("media_type") == "tv" else None
            if not value:
                raise
        self.resolved[m["id"]] = value
        return value


def stand_ins(add=None, drop=None):
    """{title folder: when last looked at} for backgrounds Tag made because no provider had one."""
    path=STATE/"stand-ins.json"
    try:
        known=json.loads(path.read_text())
    except (OSError,ValueError):
        known={}
    if add or drop:
        known.update(add or {})
        for place in drop or ():
            known.pop(place,None)
        temp=path.with_suffix(".new")
        temp.write_text(json.dumps(known,ensure_ascii=False,indent=1))
        temp.replace(path)
    return known


def replace_stand_in(app, m, place, known, now=None):
    """A real background for a title that has Tag's plain one: asked for at most once a day. True when it was replaced."""
    now=now or time.time()
    picture=Path(place)/e.FANART_NAME
    if not visual.is_stand_in(picture):   # the person put in their own, or removed it
        stand_ins(drop=[place])
        known.pop(place,None)
        return False
    if now-known.get(place,0)<86400:
        return False
    known[place]=now
    stand_ins(add={place:now})
    try:
        options=app.art_options(m["id"],"fanart",refresh=True)["candidates"]
        if not options:
            return False
        app.save_art(m["id"],"fanart",app.services.download_fanart(options[0]["url"]))
    except (e.TagError,OSError):
        return False
    stand_ins(drop=[place])
    known.pop(place,None)
    return True


def usable(p):
    return (not p.name.startswith((".","@")) and p.suffix.lower() in e.VIDEO_EXTENSIONS
        and not p.is_symlink() and p.is_file()
        and not re.search(r"(?i)(?:^|[ ._-])(sample|trailer|extras?)$",p.stem))


FILL_KINDS = {
    "nfo": "details (movie.nfo, tvshow.nfo and episode .nfo files)",
    "poster": "poster.jpg",
    "fanart": "fanart.jpg (backgrounds)",
    "banner": "banner.jpg and season banners (TV)",
    "season-poster": "season posters (TV)",
    "logo": "clearlogo.png",
    "episode-thumb": "episode pictures (TV)",
    "markers": "intro and credit markers (.edl, TV)",
}


# Kinds nobody gets unless they ask: large files from another kind of site.
OPTIONAL_KINDS = {"trailer": "trailer.mp4 (the trailer its details link to, downloaded beside each movie and show)"}
TRAILERS_PER_RUN = 40


def fetch_trailers(app,items,report,rows,progress,limit):
    """Save the trailer each title's details link to, where there is none yet. Runs after details and artwork, before markers."""
    lane=normal=None
    if TRAILER_LANE is None:   # one downloader at a time; ./run trailers has the lane already
        normal=(STATE/"lock-trailer-normal").open("a")
        lane=(STATE/"lock-trailers").open("a")
        try:
            claim(normal,1800)
            progress.write(force=True,stage="waiting for trailer download lane")
            claim(lane,1800)
        except OSError:
            lane.close()
            normal.close()
            report["trailers"]={"saved":0,"not_available":[],"waiting":len(items),"note":"Trailer lane is busy; remaining trailer work waits for the next run"}
            return
    try:
        _fetch_trailers(app,items,report,rows,progress,limit)
    finally:
        if lane:
            lane.close()
        if normal:
            normal.close()


def _fetch_trailers(app,items,report,rows,progress,limit):
    progress.write(force=True,stage="trailers",current=None)
    titles=[]
    for m in items:
        folder=app.show_dir(m)[1]
        titles.append((folder,folder/("tvshow.nfo" if m["media_type"]=="tv" else app.nfo_target(m,"title")[2])))
    kinds={str(app.show_dir(m)[1]):m for m in items}
    def note(current=None,saved=None):
        if current:
            progress.write(force=True,current=current)
        if saved:
            place=str(Path(saved).parent)
            m=kinds[place]
            row=rows.setdefault(place,dict(id=m["id"],path=place,type=m["media_type"],issues=[],seasons=0,videos=0,created=[]))
            row["created"]=row["created"]+[trailers.NAME]
            row.pop("unchanged",None)
            progress.made([saved])
    browser=(saved().get("auto") or {}).get("trailer_sign_in")
    def prefer(nfo, link):
        # Existing NFO links stay intact. Only match alternate trailers by the title's saved TMDB ID.
        m=kinds[str(Path(nfo).parent)]
        try:
            info=e.read_nfo(Path(nfo),m["media_type"])
            tmdb_id=info.get("tmdb_id")
            if tmdb_id:
                candidates=app.services.tmdb("/"+m["media_type"]+"/"+str(int(tmdb_id))+"/videos")
                return e.preferred_trailer_link(candidates,link)
        except (e.TagError,OSError,ValueError):
            if stop_requested():
                raise
        return link
    found=trailers.fetch(titles,STATE,limit,stop_requested,note,browser=browser if browser in trailers.BROWSERS else None,prefer=prefer)
    report["trailers"]={**found,"saved":len(found["saved"])}


def inventory(app,m):
    """The sidecar files Tag looks after for one title. Kinds that are turned off are left out, so they are neither made nor reported."""
    root,folder = app.show_dir(m)
    tv = m["media_type"]=="tv"
    skip = getattr(app,"skip",())
    files = [folder/name for kind,name in (("poster","poster.jpg"),("fanart","fanart.jpg"),("logo","clearlogo.png")) if kind not in skip]
    seasons = {}
    if tv:
        files += [folder/name for kind,name in (("nfo","tvshow.nfo"),("banner","banner.jpg")) if kind not in skip]
        dirs = app.season_dirs(folder)
        numbers = set(dirs) | {e.episode_numbers(p.name)[0] for p in folder.iterdir() if usable(p)}
        for n in sorted(numbers-{None}):
            videos = app.season_videos(folder,dirs,n)
            if videos:
                seasons[n] = videos
                files += [folder/app.season_art_name(folder,n,k) for k,kind in (("poster","season-poster"),("banner","banner")) if kind not in skip]
                for p in videos:
                    plain = not re.search(r"(?i)s\d+e\d+[- ._]*(?:e|-\d)\d+",p.stem) and e.episode_numbers(p.name)[0]==n
                    files += [path for kind,path in (("nfo",p.with_suffix(".nfo")),("episode-thumb",p.with_name(p.stem+"-thumb.jpg")),
                                                     ("markers",p.with_suffix(".edl"))) if kind not in skip and (kind!="markers" or plain)]
        videos = [p for group in seasons.values() for p in group]
    else:
        videos = [p for p in folder.iterdir() if usable(p)]
        if "nfo" not in skip:
            files.append(folder/app.nfo_target(m,"title")[2])
    return folder,files,videos,seasons


def validate(p):
    if p.is_symlink() or not p.is_file() or p.stat().st_size==0:
        raise ValueError("invalid file")
    if p.suffix==".nfo":
        if p.stat().st_size > e.MAX_NFO_BYTES:
            raise ValueError("oversize XML")
        data = p.read_bytes()
        if not e.nfo_is_details(p):
            raise ValueError("holds a download's notes, not details; the next fill sets it aside and writes the details")
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            # Players accept metadata followed by plain provider links. Nothing else may follow the XML.
            head, tail = re.fullmatch(rb"(.*</\w+\s*>)(.*)", data, re.S).groups() if b"</" in data else (data, b"")
            if not tail.strip() or any(not re.fullmatch(rb"https?://\S+", line.strip()) for line in tail.split()):
                raise
            root = ET.fromstring(head)
        if root.tag not in ("movie","tvshow","episodedetails","season"):
            raise ValueError("unexpected XML root")
    elif p.suffix==".edl":
        for line in p.read_text().splitlines():
            start,end,action = line.split()
            if not 0 <= float(start) < float(end) or action!="3":
                raise ValueError("unexpected marker")
    else:
        with Image.open(p) as im:
            im.load()
            if p.suffix==".png":
                low,high=im.convert("RGBA").getchannel("A").getextrema()
                # Fitting a logo to the canvas can leave its most solid pixel a shade under full (252 to 254): still a good logo.
                if im.format!="PNG" or im.size!=(800,310) or low!=0 or high<240:
                    raise ValueError("check logo size or transparency")
            elif im.format!="JPEG":
                raise ValueError("expected JPEG")


def process(app,m,mode,source):
    began=time.monotonic()
    now = time.time()
    app.unsettled=set()
    folder,files,videos,seasons = inventory(app,m)
    # An episode that is empty or was written in the last minute is still being copied in. The rest of the show
    # is ready: work on it now and leave only the new arrival for the next run.
    fresh=set() if mode=="audit" else {p for p in videos if not (st:=p.stat()).st_size or now-st.st_mtime<60}
    if fresh and len(fresh)<len(videos) and m["media_type"]=="tv":
        app.unsettled=fresh
        folder,files,videos,seasons = inventory(app,m)
    before = {p:e.file_version(p) for p in files}
    row = dict(id=m["id"],path=str(folder),type=m["media_type"],issues=[],seasons=len(seasons),videos=len(videos))
    if app.unsettled:
        row["unsettled"]=len(fresh)
        row.setdefault("notes",[]).append("%d episode(s) still arriving: left for the next run"%len(fresh))
    # A download can bring its own plain-text notes named like the video. Players and Tag expect details under
    # that name, so the notes are set aside (renamed, never deleted) and the details count as missing.
    seen=getattr(app,"checked",None) or {}
    for p in sorted({q for q in files if q.suffix==".nfo"}|{v.with_suffix(".nfo") for v in videos}):
        version=before.get(p) or e.file_version(p)
        if not version or p.is_symlink() or seen.get(str(p))==version or e.nfo_is_details(p):
            continue
        if mode=="audit":
            continue
        aside=p.with_name(p.stem+".release.txt")
        if aside.exists():
            row["issues"].append(p.name+" holds a download's notes, not details, and "+aside.name+" is already there")
            continue
        os.rename(p,aside)
        row.setdefault("notes",[]).append(p.name+" held a download's notes, not details: kept as "+aside.name)
        if p in before:
            before[p]=None
    missing = [p for p in files if not before[p]]
    def attempt(fn):
        try:
            return fn()
        except (e.TagError,ValueError,OSError,ET.ParseError) as err:
            row["issues"].append(str(err))
    if not videos:
        row["issues"].append("No recognized videos")
    elif fresh and not app.unsettled:
        row["issues"].append("Empty or recently modified video, retry after it settles")
    elif mode!="audit" and any(p.is_symlink() for p in files):
        row["issues"].append("Review symlinked sidecars")
    elif mode!="audit":
        # Files holding several episodes, or numbered for another season, get details and pictures like any other
        # (as the Tag app does) but no markers: their timings cannot be compared with their neighbours'.
        odd={p for n,group in seasons.items() for p in group
             if re.search(r"(?i)s\d+e\d+[- ._]*(?:e|-\d)\d+",p.stem) or e.episode_numbers(p.name)[0]!=n}
        if odd:
            row.setdefault("notes",[]).append("%d file(s) hold several episodes or are numbered for another season: no markers for them"%len(odd))
        app.created = {}
        app.enrich = mode=="enrich" or bool(getattr(app,"top_up_now",False))
        if mode=="install-logo":
            row["logo"]="installed" if save_logo(app,m,source.read_bytes()) else "preserved"
        elif mode=="install-art":
            root,_=app.show_dir(m)
            made=e.install_file(root,m["folder"],app.art_name,app.data_dir,m["id"],art_bytes(source.read_bytes()),"art",create_only=True)
            row["picture"]="installed" if made else "preserved"
        elif mode!="markers" and (missing or app.enrich):
            match = attempt(lambda:app.resolve(m))
            if match:
                row["match"]=match[0]
                if mode in ("fill","complete"):
                    result=attempt(lambda:app.fill(m))
                    if result:
                        row["filled"],row["unavailable"],errors=result
                        row["issues"].extend(errors)
                    if app.art_rejected.get(m["id"]):
                        row["art_rejected"]=app.art_rejected[m["id"]]
                if app.created or app.enrich:
                    row["enriched"]=attempt(lambda:app.details_title(m,now))
                if mode!="enrich" and folder/"clearlogo.png" in missing:
                    attempt(lambda:logo(app,m,row))
        if mode in ("markers","complete") and seasons and "markers" not in getattr(app,"skip",()):
            if not e.credits_listening_available():
                row["issues"].append("Missing local detection tools")
            else:
                show=dict(m)
                if (folder/"tvshow.nfo").is_file():
                    show.update(e.read_nfo(folder/"tvshow.nfo","tv"))
                app.visual_errors=[]
                row["detection"]=[]
                for n,group in seasons.items():
                    group=[v for v in group if v not in odd]
                    due={v:need for v in group if (need:=app.intro_work(v,now))}
                    if due:
                        getattr(app,"before_season",lambda:None)()   # quiet hours and other runs are waited for here
                        if stop_requested():
                            break
                    if due and attempt(lambda:app.intro_season(show,n,group,due,now)) is False:
                        row["issues"].append("Detection provider requested a pause")
                        break
                    for v in due:
                        d=app.intro_get(v) or {}
                        row["detection"].append({"video":v.name,"intro":d.get("source"),
                            "credits":(d.get("credits") or {}).get("source")})
                    getattr(app,"season_done",lambda count:None)(len(due))
                row["issues"].extend(app.visual_errors)
    row["created"]=[]
    row["updated"]=[]
    row["missing"]=[]
    # A sidecar that already passed keeps its result until its size or timestamp changes.
    # Reading every picture again over a network share made each audit as slow as the first.
    checked=getattr(app,"checked",None)
    known=lambda p,version: checked is not None and checked.get(str(p))==version
    versions={p:e.file_version(p) for p in files}
    app.last_files=files
    if hasattr(app,"seen_files"):
        app.seen_files.update(files)
    todo=[p for p in files if (v:=versions[p]) and (not before[p] or before[p]!=v or (mode=="audit" and not known(p,v)))]
    def verdict(p):
        try:
            validate(p)
        except Exception as exc:
            return exc
    pool=getattr(app,"pool",None)
    results=dict(zip(todo,pool.map(verdict,todo) if pool and len(todo)>1 else map(verdict,todo)))
    for p in files:
        name=str(p.relative_to(folder))
        version=versions[p]
        if not version:
            row["missing"].append(name)
        elif p in results:
            try:
                if results[p] is not None:
                    if checked is not None:
                        checked.pop(str(p),None)
                    raise results[p]
                if checked is not None and e.file_version(p)==version:
                    checked[str(p)]=version
                if not before[p]:
                    row["created"].append(name)
                elif before[p]!=version and name.endswith(".edl"):
                    row["updated"].append(name)
            except Exception as exc:
                row["issues"].append(f"{name}: {exc}")
    row["seconds"]=round(time.monotonic()-began,2)
    return row


def progress_paths(kind=""):
    return STATE/f"progress{kind}.json", STATE/f"progress{kind}-created.log"


class Progress:
    """A small record of the current run, read by `./run progress` while the run continues."""
    def __init__(self,mode,roots,target,kind=""):
        self.data={"action":mode,"roots":roots,"target":target,"pid":os.getpid(),"started":time.time(),"stage":"reading folders","trailer_priority_v2":True,
                   "done":0,"total":None,"unchanged":0,"created":0,"issues":0,"current":None,"recent":[]}
        self.last=0
        self.header=False
        self.file,self.log=progress_paths(kind)
        self.log.write_text("")
        self.write(force=True)

    def write(self,force=False,**changes):
        self.data.update(changes)
        now=time.time()
        if not force and now-self.last<0.5:
            return
        self.last=now
        self.data["updated"]=now
        try:
            temporary=self.file.with_name(self.file.name+".tmp")
            temporary.write_text(json.dumps(self.data,ensure_ascii=False))
            os.replace(temporary,self.file)
        except OSError:
            pass  # a progress note must never stop the run

    def move(self,kind,note):
        """The run steps aside to make markers: its main record ends here and the rest is written to the markers record."""
        self.write(force=True,stage="finished",current=None,note=note)
        self.file,self.log=progress_paths(kind)
        self.data.pop("note",None)
        self.header=False
        try:
            self.log.write_text("")
        except OSError:
            pass
        self.write(force=True)

    def made(self,lines):
        """Files made outside a title's own row (trailers): counted, shown as recent, and written to the journal for news and undo."""
        d=self.data
        d["created"]+=len(lines)
        d["recent"]=(d["recent"]+lines)[-10:]
        try:
            with self.log.open("a") as log:
                log.write("".join(line+"\n" for line in lines))
            with (STATE/"journal.log").open("a") as journal:
                if not self.header:
                    journal.write("%d\t#run %s\t%s\n"%(d["started"],d["action"],d["target"] or ""))
                    self.header=True
                journal.write("".join("%d\t%s\n"%(time.time(),line) for line in lines))
        except OSError:
            pass
        self.write(force=True)

    def title(self,row):
        d=self.data
        d["done"]+=1
        d["unchanged"]+=bool(row.get("unchanged"))
        d["issues"]+=len(row["issues"])
        d["rewritten"]=d.get("rewritten",0)+len(row.get("updated") or ())   # marker files that existed and were brought up to date
        if row["created"]:
            d["created"]+=len(row["created"])
            lines=[str(Path(row["path"])/name) for name in row["created"]]
            d["recent"]=(d["recent"]+lines)[-10:]
            try:
                with self.log.open("a") as log:
                    log.write("".join(line+"\n" for line in lines))
                with (STATE/"journal.log").open("a") as journal:  # everything Tag ever made, for news and undo
                    if not self.header:
                        journal.write("%d\t#run %s\t%s\n"%(d["started"],d["action"],d["target"] or ""))
                        self.header=True
                    journal.write("".join("%d\t%s\n"%(time.time(),line) for line in lines))
            except OSError:
                pass
        self.write(force=bool(row["created"]))


def progress_report(kind=""):
    file,log=progress_paths(kind)
    try:
        d=json.loads(file.read_text())
    except (OSError,ValueError):
        return {"running":False,"note":"No run has been recorded yet"}
    with (STATE/("lock"+kind)).open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            running=False
        except OSError:
            running=True
    end=time.time() if running else d.get("updated",d["started"])
    d["running"]=running
    if not running and d["stage"]!="finished":
        d["stage"]="stopped before finishing"
    d["minutes"]=round((end-d["started"])/60,1)
    d["started"]=time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(d["started"]))
    d["updated"]=time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(d.get("updated",end)))
    if d.get("total"):
        d["percent"]=round(100*d["done"]/d["total"],1)
    work=d.pop("episodes",None)
    if work and work.get("total"):
        left=max(0,work["total"]-work["done"])
        d["episodes"]={"need_markers":work["total"],"done":work["done"],"left":left,"percent":round(100*work["done"]/work["total"],1)}
        spent=(end-work["began"])-work.get("paused",0)
        if running and left and work["done"]>=5 and spent>0:
            minutes=spent/work["done"]*left/60
            d["episodes"]["estimate_minutes"]=round(minutes)
            d["episodes"]["estimate"]="about "+("%d h %02d min"%divmod(round(minutes),60) if minutes>=60 else "%d min"%max(1,round(minutes)))
            d["episodes"]["finish_about"]=time.strftime("%a %H:%M",time.localtime(end+minutes*60))
            d["episodes"]["note"]="Working time only; quiet hours are not counted"
        elif running and left:
            d["episodes"]["estimate"]="not enough done yet to estimate"
    if not running:
        d.pop("paused",None)
    d["created_list"]=str(log)
    d.pop("pid",None)
    return d


THUMB_BOX = (960, 540)      # always 16:9
THUMB_LIMIT = 500 * 1024    # bytes
THUMB_AT = (0.10, 0.25, 0.45)  # fractions of the running time; later ones only when a frame is nearly black


def thumb_name(video_name):
    return "."+video_name+".jpg"


def thumb_folders(values):
    """Extra video folders for thumbnails: absolute, present and outside Tag itself."""
    out=[]
    for value in values:
        p=Path(value)
        if not p.is_absolute() or p.resolve()!=p or not p.is_dir() or p==Path(p.anchor):
            raise ValueError(f"Unavailable or indirect folder: {p}")
        if p.parts[1]=="Volumes" and (len(p.parts)<4 or not os.path.ismount(Path("/Volumes")/p.parts[2])):
            raise ValueError(f"Check the mounted volume for {p}")
        if any(p.is_relative_to(o) or o.is_relative_to(p) for o in (BASE,STATE,*out)):
            raise ValueError("Thumbnail folders must be separate from one another and Tag")
        out.append(p)
    return out


def thumb_videos(root,known=()):
    """Missing thumbnails and settled video paths, independently of whether artwork exists."""
    waiting,have,recent=[],0,0
    settled=set()
    complete=True
    stack=[Path(root)]
    now=time.time()
    while stack:
        folder=stack.pop()
        try:
            entries=list(os.scandir(folder))
        except OSError:
            complete=False
            continue
        names={x.name for x in entries}
        for x in sorted(entries,key=lambda x:x.name.lower()):
            if skip_extra_media(x.name):
                continue
            if x.is_dir(follow_symlinks=False):
                stack.append(Path(x.path))
            elif x.is_file(follow_symlinks=False) and Path(x.name).suffix.lower() in e.VIDEO_EXTENSIONS-{".iso"}:
                rel=str(Path(x.path).relative_to(root))
                has_picture=thumb_name(x.name) in names
                if has_picture and rel in known:
                    # Previously settled, and no work needed: avoid a network stat.
                    have+=1
                    settled.add(rel)
                    continue
                try:
                    info=x.stat(follow_symlinks=False)
                except OSError:
                    complete=False
                    continue
                if has_picture:
                    have+=1
                is_ready=info.st_size>0 and now-info.st_mtime>=120
                if is_ready:
                    settled.add(rel)
                    if not has_picture:
                        waiting.append(Path(x.path))
                elif not has_picture:
                    recent+=1
    return waiting,have,recent,settled,complete


def thumb_frame(video,at):
    """One key frame near `at` seconds as a PIL image, already scaled down by ffmpeg.
    Non-square pixels (a vertical clip stored in a wide frame) are made square first, or the picture comes out stretched."""
    command=["ffmpeg","-nostdin","-v","error","-skip_frame","nokey","-ss",f"{at:.2f}","-i",str(video),"-map","0:v:0","-frames:v","1",
             "-vf","scale='max(2,trunc(iw*sar/2)*2)':ih,setsar=1,scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2","-f","image2pipe","-c:v","mjpeg","-q:v","3","-"]
    done=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=120)
    if done.returncode or not done.stdout:
        return None
    with Image.open(io.BytesIO(done.stdout)) as im:
        return im.convert("RGB")


def thumb_compose(frame):
    """A 960 x 540 picture. Wider frames lose their sides; narrower and vertical ones sit on a blurred copy of themselves."""
    from PIL import ImageFilter, ImageOps
    w,h=THUMB_BOX
    if frame.width*h>=frame.height*w:
        return ImageOps.fit(frame,THUMB_BOX,Image.LANCZOS)
    back=ImageOps.fit(frame,THUMB_BOX,Image.BILINEAR).filter(ImageFilter.GaussianBlur(24)).point(lambda v:v*0.55)
    front=ImageOps.contain(frame,THUMB_BOX,Image.LANCZOS)
    back.paste(front,((w-front.width)//2,(h-front.height)//2))
    return back


def thumb_bytes(video):
    probe=subprocess.run(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",str(video)],
                         stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=120)
    try:
        length=float(probe.stdout.decode("ascii","replace").strip())
    except ValueError:
        length=0
    best=None
    for part in THUMB_AT if length>0 else (0,):
        frame=thumb_frame(video,length*part)
        if frame is None:
            continue
        light=sum(frame.convert("L").resize((32,18)).tobytes())/576
        if best is None or light>best[0]:
            best=(light,frame)
        if light>=24:  # not a black or fading frame
            break
    if best is None and length>0:
        frame=thumb_frame(video,0)
        best=(0,frame) if frame is not None else None
    if best is None:
        raise ValueError("No picture could be read")
    picture=thumb_compose(best[1])
    for quality in (85,75,65,50,35):
        out=io.BytesIO()
        picture.save(out,"JPEG",quality=quality,optimize=True)
        if out.tell()<=THUMB_LIMIT:
            return out.getvalue()
    raise ValueError("Thumbnail stayed over the size limit")


def thumb_save(root,video,data):
    """Create the hidden sidecar. Never replaces: a file that appeared meanwhile stays."""
    name=thumb_name(video.name)
    directory_fd=e.open_movie_directory(root,video.parent)
    temporary=".tag-"+os.urandom(8).hex()+".tmp"
    try:
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o644,dir_fd=directory_fd)
        with os.fdopen(fd,"wb") as output:
            output.write(data)
        try:
            e.publish_new(temporary,name,directory_fd)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary,dir_fd=directory_fd)
        os.close(directory_fd)


def thumbs(folders,workers=4):
    """Hidden 16:9 thumbnails (.name.ext.jpg) beside videos in extra folders. Only missing ones are made."""
    if not all(shutil.which(t) for t in ("ffmpeg","ffprobe")):
        raise ValueError("ffmpeg and ffprobe are needed for thumbnails")
    roots=thumb_folders(folders)
    started=time.time()
    progress=Progress("thumbs",{"folders":[str(p) for p in roots]},None,kind="-thumbs")
    report={"action":"thumbs","folders":[],"failed":[]}
    jobs=[]
    inventory=STATE/"thumb-inventory.json"
    try:
        prior=json.loads(inventory.read_text())
        if not isinstance(prior,dict):
            prior={}
    except (OSError,ValueError):
        prior={}
    snapshots={}
    for root in roots:
        known=set(prior.get(str(root),[]))
        waiting,have,recent,settled,complete=thumb_videos(root,known)
        added=settled-known
        snapshots[str(root)]=(known,settled,complete)
        report["folders"].append({"path":str(root),"videos":len(waiting)+have+recent,"already":have,"too_new":recent,"created":0,"new_videos":len(added)})
        jobs+=[(root,video,report["folders"][-1]) for video in waiting]
    progress.write(force=True,stage="working",total=len(jobs))
    def one(job):
        root,video,row=job
        try:
            return job,thumb_save(root,video,thumb_bytes(video)),None
        except Exception as err:
            return job,False,str(err) if isinstance(err,(OSError,ValueError,e.TagError)) else type(err).__name__
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for (root,video,row),made,problem in pool.map(one,jobs):
            if problem:
                report["failed"].append([str(video),problem])
            row["created"]+=bool(made)
            progress.data["current"]=str(video.parent)
            progress.title({"path":str(video.parent),"created":[thumb_name(video.name)] if made else [],"issues":[problem] if problem else []})
    # Catalog updates must cover newly discovered videos even if they arrived
    # with a thumbnail or thumbnail creation failed. No duplicate full-library
    # rescan, and no alerts for unchanged folders. A partial scan never forgets
    # previously seen paths. A failed launch retries the new paths next time.
    command=(saved().get("auto") or {}).get("after_run")
    for row in report["folders"]:
        path=row["path"]
        known,settled,complete=snapshots[path]
        refresh=row["new_videos"] or row["created"]
        launched=care.after_run(command,path) if refresh else None
        row["catalog_update_started"]=launched
        if launched is False:
            continue
        prior[path]=sorted(settled if complete else known|settled)
    temporary=inventory.with_suffix(".new")
    temporary.write_text(json.dumps(prior,ensure_ascii=False))
    temporary.replace(inventory)
    progress.write(force=True,stage="finished",current=None)
    report["summary"]={"videos":sum(r["videos"] for r in report["folders"]),"created":sum(r["created"] for r in report["folders"]),
                       "already":sum(r["already"] for r in report["folders"]),"new_videos":sum(r["new_videos"] for r in report["folders"]),"issues":len(report["failed"]),
                       "seconds":round(time.time()-started,1)}
    return report


REMOVE_KINDS = {
    "banner": "banner.jpg and season banners",
    "fanart": "fanart.jpg (backgrounds)",
    "poster": "poster.jpg",
    "season-poster": "season posters",
    "logo": "clearlogo.png",
    "episode-thumb": "episode pictures (<video>-thumb.jpg)",
    "nfo": "movie.nfo, tvshow.nfo and episode .nfo files",
    "markers": "intro and credit markers (<video>.edl)",
    "video-thumb": "hidden thumbnails in the extra video folders (.<video>.jpg)",
    "trailer": "trailer.mp4 beside movies and shows",
}


def remove_matches(folder,kinds,level):
    """Names in one folder that belong to the chosen kinds. level: movie, show or season.
    Only Tag's own file names are matched; other pictures and documents are never touched."""
    try:
        entries=[x for x in os.scandir(folder) if x.is_file(follow_symlinks=False)]
    except OSError:
        return []
    stems={Path(x.name).stem.casefold() for x in entries if not x.name.startswith(".") and Path(x.name).suffix.lower() in e.VIDEO_EXTENSIONS}
    out=[]
    for x in entries:
        name=x.name
        low=name.casefold()
        if name.startswith("."):
            continue
        kind=None
        if level in ("movie","show"):
            kind={"fanart.jpg":"fanart","poster.jpg":"poster","clearlogo.png":"logo","trailer.mp4":"trailer"}.get(low)
            if low in ("movie.nfo","tvshow.nfo"):
                kind="nfo"
        if level=="show":
            if low=="banner.jpg" or re.fullmatch(r"season(?:\d{1,4}|-specials)-banner\.jpg",low):
                kind="banner"
            elif re.fullmatch(r"season(?:\d{1,4}|-specials)-poster\.jpg",low):
                kind="season-poster"
        if kind is None:
            if low.endswith("-thumb.jpg") and low[:-len("-thumb.jpg")] in stems:
                kind="episode-thumb"
            elif low.endswith(".nfo") and low[:-4] in stems:
                kind="nfo"
            elif low.endswith(".edl") and low[:-4] in stems:
                kind="markers"
        if kind in kinds:
            out.append((kind,name,x.stat(follow_symlinks=False).st_size))
    return out


def keep_copy(stamp,manifest,path):
    """Copy a file about to be deleted into .state/kept/<stamp>/, and note where it came from."""
    copy=STATE/"kept"/stamp/("%05d-%s"%(len(manifest),path.name))
    copy.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(path,copy)
    if copy.stat().st_size!=path.stat().st_size:
        raise ValueError("The kept copy is incomplete")
    manifest.append({"from":str(path),"copy":copy.name})
    (copy.parent/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False))


def kept(restore=None,delete=None,confirm=False,older_than=None):
    """The copies Tag kept of files it removed: list them, put a set back, or delete a set for good."""
    base=STATE/"kept"
    sets={}
    for folder in sorted(base.iterdir()) if base.is_dir() else []:
        try:
            manifest=json.loads((folder/"manifest.json").read_text())
        except (OSError,ValueError):
            continue
        sets[folder.name]=(folder,manifest)
    age=lambda folder:int((time.time()-(folder/"manifest.json").stat().st_mtime)//86400)
    size=lambda folder,manifest:round(sum((folder/row["copy"]).stat().st_size for row in manifest if (folder/row["copy"]).exists())/1048576,1)
    if older_than is not None:
        old=[(name,folder,manifest) for name,(folder,manifest) in sets.items() if age(folder)>=older_than]
        rows=[{"set":name,"files":len(manifest),"megabytes":size(folder,manifest),"days_old":age(folder)} for name,folder,manifest in old]
        if not confirm:
            return {"action":"kept","would_delete":rows,"note":"Nothing was deleted. Add --confirm to delete these copies for good."}
        for name,folder,manifest in old:
            shutil.rmtree(folder)
        return {"action":"kept","deleted":rows}
    chosen=restore or delete
    if chosen:
        if chosen not in sets:
            raise ValueError("No kept set with that name")
        folder,manifest=sets[chosen]
        if restore:
            back,skipped=0,0
            for row in manifest:
                target=Path(row["from"])
                if target.exists() or not target.parent.is_dir():
                    skipped+=1
                    continue
                directory_fd=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY)
                temporary=".tag-"+os.urandom(8).hex()+".tmp"
                try:
                    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o644,dir_fd=directory_fd)
                    with os.fdopen(fd,"wb") as output:
                        output.write((folder/row["copy"]).read_bytes())
                    try:
                        e.publish_new(temporary,target.name,directory_fd)
                        back+=1
                    except FileExistsError:
                        skipped+=1
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary,dir_fd=directory_fd)
                    os.close(directory_fd)
            return {"action":"kept","restored":back,"left_alone":skipped,"note":"Files that exist again, or whose folder is gone, were left alone. The copies are still kept."}
        if not confirm:
            return {"action":"kept","would_delete":{"set":chosen,"files":len(manifest)},"note":"Nothing was deleted. Add --confirm to delete these copies for good."}
        shutil.rmtree(folder)
        return {"action":"kept","deleted":{"set":chosen,"files":len(manifest)}}
    rows=[{"set":name,"files":len(manifest),"megabytes":size(folder,manifest),"days_old":age(folder),
           "example":manifest[0]["from"] if manifest else None} for name,(folder,manifest) in sets.items()]
    return {"action":"kept","sets":rows,"total_megabytes":round(sum(r["megabytes"] for r in rows),1),"folder":str(base),
            "note":"Copies stay until the person asks to delete them: --forget NAME, or --older-than DAYS, each with --confirm."}


def remove(roots,kinds,folders=(),target=None,confirm=False,keep=True):
    """List (default) or delete Tag's sidecar files of the chosen kinds. Videos are never touched."""
    unknown=set(kinds)-set(REMOVE_KINDS)
    if not kinds or unknown:
        raise ValueError("Choose kinds from: "+", ".join(REMOVE_KINDS))
    library_kinds=set(kinds)-{"video-thumb"}
    found=[]  # (root, folder, kind, name, size)
    hidden=lambda name: name.startswith((".","#","@"))
    if library_kinds:
        check_roots(roots)
        for media,root in roots.items():
            root=Path(root)
            for title in sorted((x for x in root.iterdir() if x.is_dir() and not x.is_symlink() and not hidden(x.name)),key=lambda x:x.name.casefold()):
                if target is not None and str(title)!=target:
                    continue
                places=[(title,"movie" if media=="movie" else "show")]
                if media=="tv":
                    places+=[(x,"season") for x in sorted(title.iterdir()) if x.is_dir() and not x.is_symlink() and not hidden(x.name)]
                for folder,level in places:
                    found+=[(root,folder,*match) for match in remove_matches(folder,library_kinds,level)]
    if "video-thumb" in kinds:
        for root in thumb_folders(folders):
            stack=[root]
            while stack:
                folder=stack.pop()
                try:
                    entries=list(os.scandir(folder))
                except OSError:
                    continue
                names={x.name for x in entries}
                for x in entries:
                    if x.is_dir(follow_symlinks=False):
                        if not skip_extra_media(x.name):
                            stack.append(Path(x.path))
                    elif x.name.startswith(".") and x.name.endswith(".jpg") and x.name[1:-4] in names \
                            and Path(x.name[1:-4]).suffix.lower() in e.VIDEO_EXTENSIONS and x.is_file(follow_symlinks=False):
                        found.append((root,folder,"video-thumb",x.name,x.stat(follow_symlinks=False).st_size))
    report={"action":"remove","confirmed":bool(confirm),
            "kinds":{k:{"what":REMOVE_KINDS[k],"files":0,"megabytes":0.0} for k in kinds},"failed":[]}
    for root,folder,kind,name,size in found:
        report["kinds"][kind]["files"]+=1
        report["kinds"][kind]["megabytes"]+=size/1048576
    for row in report["kinds"].values():
        row["megabytes"]=round(row["megabytes"],1)
    report["examples"]=[str(folder/name) for root,folder,kind,name,size in found[:12]]
    report["found"]=len(found)
    removed=0
    if confirm and found:
        log=STATE/("removed-"+time.strftime("%Y%m%dT%H%M%S")+".log")
        progress=Progress("remove",{"kinds":list(kinds)},target)
        progress.write(force=True,stage="removing",total=len(found))
        stamp,manifest=time.strftime("%Y%m%dT%H%M%S"),[]
        with log.open("a") as lines:
            for root,folder,kind,name,size in found:
                if stop_requested():
                    report["stopped"]="Stopped on request"
                    break
                try:
                    directory_fd=e.open_movie_directory(root,folder)
                    try:
                        info=os.stat(name,dir_fd=directory_fd,follow_symlinks=False)
                        import stat as stat_module
                        if not stat_module.S_ISREG(info.st_mode):
                            raise ValueError("Not a regular file")
                        if keep:
                            keep_copy(stamp,manifest,folder/name)
                        os.unlink(name,dir_fd=directory_fd)
                    finally:
                        os.close(directory_fd)
                    removed+=1
                    lines.write(str(folder/name)+"\n")
                except (OSError,ValueError,e.TagError) as err:
                    report["failed"].append([str(folder/name),str(err)])
                progress.data["done"]+=1
                progress.write()
        progress.write(force=True,stage="finished")
        report["removed_list"]=str(log)
        if keep and manifest:
            report["kept"]={"set":stamp,"files":len(manifest),"note":"Copies are kept; `kept --restore %s` puts them back"%stamp}
    report["removed"]=removed
    if not confirm:
        report["note"]="Nothing was removed. This is the list only; run again with --confirm to delete these files. "+("Tag keeps a copy of each, which `kept` lists and can put back." if keep else "No copies will be kept.")
    report["summary"]={"found":len(found),"removed":removed,"issues":len(report["failed"])}
    return report


def free(name):
    """True when nobody holds this lock. Only looks for a moment; a run that starts meanwhile tries again (see claim)."""
    with (STATE/name).open("a") as probe:
        try:
            fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            return False
    return True


def claim(lock,seconds=3.0):
    """Take a lock, trying for a few seconds: progress and the listener look at locks for an instant, which must not turn a run away."""
    until=time.monotonic()+seconds
    while True:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic()>=until:
                raise
            time.sleep(0.2)


def step_aside(progress,save):
    """Markers are the last and least urgent work. Before a run starts on them it hands the library back, so a new run,
    an import or trailers never wait for markers. False when another run is already making markers: leave them to it."""
    global SIDE,KIND,LANE,MAIN_LOCK
    if MAIN_LOCK is None:
        return True
    lane=(STATE/"lock-markers").open("a")
    try:
        claim(lane,60)
    except OSError:
        lane.close()
        return False
    save()   # what the run has read so far, while the library is still its own
    progress.move("-markers","Details, artwork and trailers are done. Markers continue behind everything else; nothing waits for them.")
    SIDE,KIND,LANE=True,"-markers",lane
    fcntl.flock(MAIN_LOCK,fcntl.LOCK_UN)
    MAIN_LOCK=None
    return True


def stand_back(progress):
    """Marker work pauses while any other run works, and carries on when it is done."""
    waited=False
    while KIND=="-markers" and not stop_requested() and not free("lock"):
        waited=True
        progress.write(force=True,paused="another run is working; markers carry on when it is done")
        time.sleep(5)
    if waited:
        progress.data.pop("paused",None)
        progress.write(force=True)


# Said when a run is turned away. The listener looks for the first three words.
BUSY = ("Resource temporarily unavailable: another Tag run of the same kind is working (see ./run progress). "
        "Markers and trailers never cause this; they stand back for other work.")


BEGAN = time.time()


def stop_requested():
    """A stop asks the runs that are going to end. One made before this run began was meant for another."""
    try:
        return (STATE/"stop-request").stat().st_mtime>=BEGAN-1
    except OSError:
        return False


def merge_rows(first,second):
    """One row for a title handled in two passes (details and artwork, then markers)."""
    row={**first,**second}
    row["created"]=first["created"]+second["created"]
    row["updated"]=(first.get("updated") or [])+(second.get("updated") or [])
    row["issues"]=first["issues"]+[x for x in second["issues"] if x not in first["issues"]]
    row["seconds"]=round(first.get("seconds",0)+second.get("seconds",0),2)
    if not (first.get("unchanged") and second.get("unchanged")):
        row.pop("unchanged",None)
    return row


def details_due(m,now):
    """True when a title's existing NFOs have not been looked at since it changed, or their re-check time has come."""
    return bool(m.get("has_nfo")) and (m.get("details_seen")!=m.get("fingerprint") or m.get("details_next",0)<=now)


_folder_known=e.folder_known


def folder_known(cache,folder):
    """In a run for one title, every other title is taken as Tag last saw it, without reading its folder again.
    Its saved record is kept as it was, so the next whole-library run still notices anything that changed there."""
    only=cache.get("only") if cache else None
    place=str(folder)
    if only and place!=only and not only.startswith(place+os.sep):
        record=cache["old"].get(place)
        stored=cache["stored"].get(record["entry"].get("id")) if record else None
        if stored and stored.get("active",True):
            cache["new"][place]=record
            return {**record["entry"],**{k:stored[k] for k in record["entry"] if k in stored}}
        # A title that arrived since the folder memory was last saved (a full run saves it; a one-title run does not)
        # is taken from Tag's own record of it, so each new import is not read again for every other import.
        stored=cache["places"].get(place)
        keys=cache["shape"].get(stored.get("media_type")) if stored else None
        if keys and stored.get("active",True) and all(k in stored for k in keys):
            return {k:stored[k] for k in keys}
    return _folder_known(cache,folder)


e.folder_known=folder_known


def details_done(roots):
    """Count every title's existing NFOs as looked at now, so the top-up waits for a change or the weekly re-check."""
    check_roots(roots)
    key=hashlib.sha256(json.dumps(roots,sort_keys=True).encode()).hexdigest()[:20]
    now,count=time.time(),0
    with contextlib.closing(Library(root=roots.get("movie",STATE/key/"disabled"),tv_root=roots.get("tv",False),
                                   data_dir=STATE/key,auto_fetch=False,services=services())) as app:
        for m in app._all():
            if m.get("active") and m.get("has_nfo"):
                m.update(details_seen=m.get("fingerprint"),details_next=now+app.DETAILS_RECHECK+60,details_checked=now)
                app._save(m)
                count+=1
    return count


def execute(roots,mode,target=None,source=None,provider=None,fast=False,workers=2,full=False,between=None,skip=None,auto=None,match=None,art_name=None,extras=(),limit=None):
    check_roots(roots)
    if target is not None and (not target.strip() or not Path(target).is_absolute()):
        raise ValueError("Use an exact absolute title path")
    key=hashlib.sha256(json.dumps(roots,sort_keys=True).encode()).hexdigest()[:20]
    state=STATE/key
    report={"action":mode,"roots":roots,"titles":[],"issues":[]}
    progress=Progress(mode,roots,target,KIND or ("-priority" if SIDE else ""))
    with contextlib.closing(Library(root=roots.get("movie",state/"disabled"),tv_root=roots.get("tv",False),
                                   data_dir=state,auto_fetch=False,services=provider or services())) as app:
        app.resolved={}
        app.art_rejected={}
        checked_path=state/"checked.json"
        try:
            app.checked=json.loads(checked_path.read_text()) if checked_path.is_file() else {}
        except (OSError,ValueError):
            app.checked={}
        app.pool=concurrent.futures.ThreadPoolExecutor(8)
        # Title folders whose own and season folders are unchanged are not opened again. --full reads everything.
        folders=state/"folders.json"
        try:
            old=json.loads(folders.read_text()) if folders.is_file() and not full else {}
        except (OSError,ValueError):
            old={}
        auto=auto or {}
        app.adopt_edl=bool(auto.get("adopt_markers"))
        app.art_name=art_name
        top_up=bool(auto.get("top_up")) and "nfo" not in (skip or ())
        app.skip=frozenset(skip or ())
        if old.pop("__skip",None)!=sorted(app.skip):  # remembered rows were made under other choices of what to fill
            for record in old.values():
                if isinstance(record,dict):
                    record.pop("row",None)
        app.folder_cache={"old":old,"new":{"__skip":sorted(app.skip)},"hits":set()}
        app.db.execute("PRAGMA busy_timeout=120000")   # a priority run and a full run share this database
        if target and mode!="install-logo" and Path(target).is_dir():
            rows=app._all()
            shape={}
            for record in old.values():
                if isinstance(record,dict) and isinstance(record.get("entry"),dict):
                    shape.setdefault(record["entry"].get("media_type"),list(record["entry"]))
            app.folder_cache.update(only=str(Path(target).absolute()),stored={m["id"]:m for m in rows},shape=shape,
                                    places={str(Path(m["root"])/m["folder"]):m for m in rows if m.get("root") and m.get("folder")})
        app.seen_files=set()
        app.fast=fast
        app.workers=workers
        if mode in ("complete","markers"):
            report["timing_priority"]="short local windows" if fast else "local"
            report["visual_reader"]=visual.reader()
            if not visual.reader() and "tv" in roots:
                report["issues"].append("No local OCR tool. Visual detection unavailable.")
        app.settings["libraries"]=[{"path":p,"type":k} for k,p in roots.items()]
        app.scan()
        if app.scan_error:
            report["issues"].append(app.scan_error)
        saved_at=[time.time()]
        def save_memory():
            # What Tag has read and checked, saved as it goes so a stopped run costs nothing to resume.
            # A priority run beside a full run does not save: the full run holds its own copy.
            saved_at[0]=time.time()
            for path,data in () if SIDE else ((checked_path,app.checked),(folders,app.folder_cache["new"])):
                temporary=path.with_name(path.name+".tmp")
                temporary.write_text(json.dumps(data))
                os.replace(temporary,path)
        if not app.scan_error:
            save_memory()
        whole=target is None and not SIDE
        counts={"finished":0,"title":0,"due":{},"paused":0.0}
        def season_done(count):
            counts["title"]+=count
            work=progress.data.get("episodes")
            if work:
                work["done"]=min(work["total"],counts["finished"]+counts["title"])
                progress.write()
        def wait_quiet():
            began=None
            while not stop_requested():
                until=care.quiet_until((saved().get("auto") or {}).get("quiet"))
                if not until:
                    break
                began=began or time.time()
                progress.write(force=True,paused="quiet hours until "+time.strftime("%H:%M",time.localtime(until)))
                time.sleep(20)
            if began:
                counts["paused"]+=time.time()-began
                if progress.data.get("episodes"):
                    progress.data["episodes"]["paused"]=counts["paused"]
                progress.data.pop("paused",None)
                progress.write(force=True)
        app.season_done=season_done
        app.before_season=(lambda: (wait_quiet(),stand_back(progress))) if whole else (lambda: stand_back(progress))
        items=[m for m in app._all() if m.get("active") and (target is None or target == str(app.item_root(m)/m["folder"]))
               and not (app.library_errors.get(str(app.item_root(m))) and mode!="audit")]
        # complete runs in two passes: details and artwork for every title first, markers (the slow part) last.
        passes=("fill","markers") if mode=="complete" else (mode,)
        per_run=limit if limit is not None else None if target or mode=="trailers" else ((auto or {}).get("trailers_per_run",TRAILERS_PER_RUN) or None)
        rows={}
        if match is not None:   # the person named the right title for this folder
            if len(items)!=1:
                raise ValueError("Target not found")
            app.match(items[0]["id"],match)
            items=[app.get(items[0]["id"])]
            report["matched"]={"folder":items[0]["folder"],"number":int(match)}
        for number,step in enumerate(passes):
            if step=="trailers":
                fetch_trailers(app,items,report,rows,progress,per_run)
                continue
            if step=="markers" and not step_aside(progress,save_memory):
                report["markers_note"]="Another run is already making markers; this run left them to it"
                continue
            label={"fill":"details and artwork","markers":"markers"}.get(step,"working") if len(passes)>1 else "working"
            progress.data["done"]=progress.data["unchanged"]=0  # both count titles within the current pass
            progress.write(force=True,stage=label,total=len(items))
            if step=="markers" and whole and "markers" not in app.skip and getattr(app,"intros_on",True):
                # Count the episodes that need marker work, so progress can say how many are left and about how long.
                progress.write(force=True,current="counting the episodes that need markers")
                with contextlib.suppress(Exception):
                    for show,season,videos,due in app.intro_seasons(time.time()):
                        counts["due"][show["id"]]=counts["due"].get(show["id"],0)+len(due)
                    progress.write(force=True,episodes={"total":sum(counts["due"].values()),"done":0,"began":time.time()})
            plain=stand_ins()
            for m in items:
                if stop_requested():
                    report["stopped"]="Stopped on request before "+m["folder"]
                    break
                progress.write(force=True,current=m["folder"])
                try:
                    place=str(app.item_root(m)/m["folder"])
                    if step=="fill" and place in plain and "fanart" not in app.skip and replace_stand_in(app,m,place,plain):
                        report.setdefault("fanart_found_later",[]).append(place)
                    record=app.folder_cache["new"].get(place) or {}
                    row=record.get("row") if place in app.folder_cache["hits"] else None
                    waiting=[name for name in row["missing"] if not (step=="fill" and name.endswith(".edl"))] if row else []  # markers are not fill's work
                    reuse=row and (row["checked"] if step=="audit" else step in ("fill","logos","markers") and not waiting and not row["issues"] and not row.get("unsettled"))
                    # Existing NFOs are topped up (ratings, cast, trailers that arrived later) when the title is due, about weekly.
                    app.top_up_now=top_up and step=="fill" and match is None and details_due(m,time.time())
                    if match is not None:
                        reuse=False
                    if reuse and not app.top_up_now:
                        app.seen_files.update(Path(x) for x in record.get("files",[]))
                        row={**{k:v for k,v in row.items() if k!="checked"},"created":[],"seconds":0.0,"unchanged":True}
                    else:
                        row=process(app,m,step,source)
                        if app.top_up_now and not any("retry after it settles" in x for x in row["issues"]):
                            current=app.get(m["id"])
                            current.update(details_seen=current.get("fingerprint"),details_next=time.time()+app.DETAILS_RECHECK+60,details_checked=time.time())
                            app._save(current)
                        if record and step in ("audit","fill","logos","markers") and not row["created"] and "detection" not in row:
                            record["row"]={**{k:row[k] for k in ("id","path","type","issues","seasons","videos","missing")},"checked":step=="audit"}
                            record["files"]=[str(x) for x in app.last_files]
                        elif record:
                            record.pop("row",None)
                    rows[place]=merge_rows(rows[place],row) if place in rows else row
                    if step=="markers" and progress.data.get("episodes"):
                        counts["finished"]+=counts["due"].get(m["id"],0)
                        counts["title"]=0
                        progress.data["episodes"]["done"]=min(progress.data["episodes"]["total"],counts["finished"])
                    progress.title(row)
                    if time.time()-saved_at[0]>60:
                        save_memory()
                except Exception as err:
                    progress.data["done"]+=1
                    progress.data["issues"]+=1
                    report["issues"].append([m["folder"],str(err) if isinstance(err,(OSError,e.TagError,ValueError)) else type(err).__name__])
            if "stopped" in report:
                break
            if step=="fill" and "trailer" in extras and art_name is None and source is None:
                fetch_trailers(app,items,report,rows,progress,per_run)
            if between and number==0 and len(passes)>1:
                between(report)
        if between and len(passes)==1 and "stopped" not in report:
            between(report)
        report["titles"]=list(rows.values())
        app.pool.shutdown()
        if target is None and "stopped" not in report:  # entries for sidecars that are gone leave with a full run
            seen={str(p) for p in app.seen_files}
            app.checked={k:v for k,v in app.checked.items() if k in seen}
        save_memory()
    progress.write(force=True,stage="finished",current=None)
    if target and not report["titles"]:
        report["issues"].append("Target not found or skipped")
    if stand_ins():
        report["no_fanart"]=sorted(stand_ins())   # titles carrying Tag's plain background: the person may want to add a picture
    rows=report["titles"]
    report["summary"]={k:sum(r["type"]==k for r in rows) for k in ("movie","tv")}
    report["summary"].update(episodes=sum(r["videos"] for r in rows if r["type"]=="tv"),
        seasons=sum(r["seasons"] for r in rows),created=sum(len(r["created"]) for r in rows),
        markers_updated=sum(len(r.get("updated") or ()) for r in rows),
        issues=len(report["issues"])+sum(len(r["issues"]) for r in rows))
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",nargs="?",choices=(*MODES,"configure","doctor","install-logo","settings","progress","thumbs","photos","metadata","stop","remove","kinds","managers","listen","setup","upcoming","downloads","tidy","health","library","news","request","activity","trailers","match","replace","kept","auto","undo","inbox"))
    parser.add_argument("--default",choices=MODES)
    parser.add_argument("--movies")
    parser.add_argument("--tv")
    parser.add_argument("--target",help="One exact absolute title path from the current audit")
    parser.add_argument("--source",type=Path)
    parser.add_argument("--folder",action="append",help="With thumbs or photos: a folder. Repeat for more")
    parser.add_argument("--save",action="store_true",help="With thumbs or photos: remember the given folders")
    parser.add_argument("--limit",type=int,help="With trailers: fetch at most this many now")
    parser.add_argument("--trailer-sign-in",choices=(*trailers.BROWSERS,"off"),help="With auto: when the video site asks for a sign-in or turns trailer downloads away, use this browser's sign-in (off = never)")
    parser.add_argument("--trailers-per-run",type=int,help="With auto: the most trailers an ordinary run fetches (default 40, 0 for no limit)")
    parser.add_argument("--off",action="append",choices=(*FILL_KINDS,*OPTIONAL_KINDS),help="With kinds: stop making this kind. Repeat for more")
    parser.add_argument("--on",action="append",choices=(*FILL_KINDS,*OPTIONAL_KINDS),help="With kinds: make this kind again. Repeat for more")
    parser.add_argument("--sonarr",help="With managers: Sonarr's address, such as http://192.168.1.10:8989, or off")
    parser.add_argument("--radarr",help="With managers: Radarr's address, or off")
    parser.add_argument("--sabnzbd",help="With managers: SABnzbd's address, or off")
    parser.add_argument("--port",type=int,default=listen.PORT,help="With listen: the port to listen on")
    parser.add_argument("--days",type=int,help="With upcoming: days from today, 1 for today only (default 7). With downloads: days back (default 2)")
    parser.add_argument("--auto",choices=("on","off"),help="With tidy: also tidy a title by itself when the listener handles an import")
    parser.add_argument("--about",choices=("summary","4k","incomplete","recent","largest","collections","subtitles"),help="With library: the question")
    parser.add_argument("--language",default="eng",help="With library --about subtitles: three-letter language, default eng")
    parser.add_argument("--find",help="With request: a name to look up")
    parser.add_argument("--type",choices=("movie","show"),help="With request --find: movie or show")
    parser.add_argument("--tmdb",type=int,help="With request: the movie's TMDB number")
    parser.add_argument("--tvdb",type=int,help="With request: the show's TVDB number")
    parser.add_argument("--profile",help="With request: the quality profile's name, if not the usual one")
    parser.add_argument("--search",action="store_true",help="With request: search for what is missing of a title that is already there")
    parser.add_argument("--import",dest="import_id",metavar="ID",help="With activity: import this blocked download as the title the app proposes")
    parser.add_argument("--reject",dest="reject_id",metavar="ID",help="With activity: remove this download, never take that release again, search again")
    parser.add_argument("--redownload",metavar="PATH",help="With activity: delete this library video through Sonarr or Radarr and search for another copy")
    parser.add_argument("--no-copy",action="store_true",help="With remove: do not keep a copy of what is deleted")
    parser.add_argument("--restore",help="With kept: put this set's files back where they are missing")
    parser.add_argument("--forget",help="With kept: delete this set of copies for good (needs --confirm)")
    parser.add_argument("--tidy",choices=("on","off"),help="With auto: the listener tidies a title before filling it")
    parser.add_argument("--top-up",choices=("on","off"),help="With auto: ordinary runs also add missing details to NFOs that already exist")
    parser.add_argument("--adopt-markers",choices=("on","off"),help="With auto: treat .edl files in Tag's own form as Tag's, so they can be updated")
    parser.add_argument("--quiet",help='With auto: hours when a full run pauses its marker work, as "22:00-07:00", or "off"')
    parser.add_argument("--notify",help='With auto: a command that delivers an alert (the text is added as its last argument), or "off"')
    parser.add_argument("--upkeep",choices=("on","off"),help="With auto: a plain run and the listener (hourly) also keep Sonarr's and Radarr's Activity in order")
    parser.add_argument("--replace-problems",choices=("on","off"),help="With auto: an assistant may reject a wrong release or fetch a damaged video again without asking each time")
    parser.add_argument("--announce",help='With auto: a command that says a title was added once the listener has finished it (the text, such as "Added: Title", is its last argument), or "off"')
    parser.add_argument("--after-run",help='With auto: a command started when a run that may have written files ends (nothing is added to it; a run for one title puts its folder in the environment, TAG_TARGET), or "off"')
    parser.add_argument("--assistant",help='With auto: the command that starts an assistant on Tag\'s inbox when something waits there (the request is added as its last argument), or "off"')
    parser.add_argument("--settled",metavar="ID",help="With inbox: this item is dealt with; take it out")
    parser.add_argument("--leave",metavar="ID",help="With inbox: set this item aside for the person (give --why)")
    parser.add_argument("--why",help="With inbox --leave: the reason, in a sentence")
    parser.add_argument("--daily-summary",choices=("on","off"),help="With auto: one alert a day saying what Tag did")
    parser.add_argument("--older-than",type=int,help="With kept: the sets at least this many days old (delete them with --confirm)")
    parser.add_argument("--run",help="With undo: the run whose files to list or remove")
    parser.add_argument("--details-done",action="store_true",help="With auto: count every title's existing NFOs as topped up now")
    parser.add_argument("--full-run-hours",type=int,help="With auto: the listener starts a full run this often; 0 for never")
    parser.add_argument("--done",action="store_true",help="With setup: the first-run questions have all been asked")
    parser.add_argument("--kind",action="append",choices=tuple(REMOVE_KINDS),help="With remove: what to remove. Repeat for more")
    parser.add_argument("--confirm",action="store_true",help="With remove: really delete. Without it the files are only listed")
    parser.add_argument("--background",action="store_true",help="With markers and --target: work behind everything else; no other run ever waits for it")
    parser.add_argument("--priority",action="store_true",help="With an action and --target: run now, beside a full run if one is going")
    parser.add_argument("--fast",action="store_true",help="Fingerprint the first 240 and last 150 seconds instead of 600 each")
    parser.add_argument("--full",action="store_true",help="Open every title folder again, including unchanged ones")
    parser.add_argument("--workers",type=int,choices=(1,2),default=2,help="Parallel fingerprint readers")
    args=parser.parse_args()
    if args.background and (not args.target or args.mode!="markers" or args.priority):
        parser.error("--background belongs to markers with --target")
    if args.priority and (not args.target or args.mode not in ("fill","complete","markers","tidy","match","replace")):
        parser.error("--priority goes with fill, complete, markers, tidy, match or replace and a --target")
    if args.fast and args.mode not in ("complete","markers"):
        parser.error("--fast requires an explicit complete or markers action")
    roots={k:v for k,v in (("movie",args.movies),("tv",args.tv)) if v is not None}
    config=json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    if args.mode in ("progress","stop"):
        parser.error(args.mode+" takes no options")
    this=sys.modules[__name__]
    auto=dict(config.get("auto") or {})
    if args.mode=="auto" or (args.mode=="tidy" and args.auto):
        if args.quiet:
            if args.quiet!="off" and not care.quiet_spec(args.quiet):
                parser.error('--quiet is like "22:00-07:00", or "off"')
            auto["quiet"]=None if args.quiet=="off" else args.quiet
        if args.notify:
            auto["notify"]=None if args.notify=="off" else args.notify
        if args.announce:
            auto["announce"]=None if args.announce=="off" else args.announce
        if args.after_run:
            auto["after_run"]=None if args.after_run=="off" else args.after_run
        if args.assistant:
            if args.assistant!="off":
                try:
                    first=shlex.split(args.assistant)[:1]
                except ValueError:
                    first=[]
                if not first or not os.path.isabs(first[0]) or not shutil.which(first[0]):
                    parser.error("--assistant is a command this computer can run, starting with the full path to the program, or \"off\"")
            auto["assistant"]=None if args.assistant=="off" else args.assistant
        for key,value in (("tidy",args.tidy or args.auto),("top_up",args.top_up),("adopt_markers",args.adopt_markers),("daily_summary",args.daily_summary),
                          ("upkeep",args.upkeep),("replace_problems",args.replace_problems)):
            if value:
                auto[key]=value=="on"
        if args.trailer_sign_in:
            auto["trailer_sign_in"]=None if args.trailer_sign_in=="off" else args.trailer_sign_in
        if args.trailers_per_run is not None:
            if args.trailers_per_run<0:
                parser.error("--trailers-per-run is 0 (no limit) or more")
            auto["trailers_per_run"]=args.trailers_per_run
        if args.full_run_hours is not None:
            if not 0<=args.full_run_hours<=24*30:
                parser.error("--full-run-hours is 0 (never) to 720")
            auto["full_run_hours"]=args.full_run_hours
        if auto!=(config.get("auto") or {}):
            save_config({**config,"auto":auto})
        marked=details_done(config["roots"]) if args.details_done and config.get("roots") else None
        return {**({"details_counted_as_done":marked} if marked is not None else {}),"auto":{"tidy":bool(auto.get("tidy")),"top_up":bool(auto.get("top_up")),"adopt_markers":bool(auto.get("adopt_markers")),
                        "full_run_hours":auto.get("full_run_hours") or 0,"quiet":auto.get("quiet") or "off",
                        "alerts":"on" if auto.get("notify") else "off","daily_summary":bool(auto.get("daily_summary")),"after_run":"on" if auto.get("after_run") else "off",
                        "announce":"on" if auto.get("announce") else "off",
                        "assistant":auto.get("assistant") or "off",
                        "upkeep":bool(auto.get("upkeep")),"replace_problems":bool(auto.get("replace_problems")),
                        "trailers_per_run":auto.get("trailers_per_run",TRAILERS_PER_RUN),"trailer_sign_in":auto.get("trailer_sign_in") or "off"},
                "meaning":{"tidy":"the listener tidies a title's left-behind files before filling it after an import",
                           "top_up":"ordinary runs also add missing details (ratings, cast, trailers) to NFOs that already exist, about weekly per title",
                           "adopt_markers":".edl files in Tag's own form that this copy did not write (the Tag app's) are treated as Tag's and updated",
                           "full_run_hours":"the listener starts a full run of the saved default action this often (0 = never)",
                           "quiet":"hours when a full run pauses its marker work; imports are still handled",
                           "alerts":"the listener runs the person's alert command when something goes wrong (an import fails, the share or the managers stay away)",
                           "daily_summary":"one alert a day saying what Tag did",
                           "after_run":"the person's command is started whenever a run that may have written files ends, so that whatever keeps its own list of the library looks again",
                           "announce":"the person's command is run with one line (Added: Title or Show updated: Show) when the listener has finished a newly imported title, details and pictures included: for a message on a TV or a phone",
                           "assistant":"off, or the command the listener runs when Tag's inbox holds something new (a download to judge, a logo to make, a picture to look at): any assistant with a command line; it is started only then, at most once a day and three times for the same item",
                           "trailer_sign_in":"off, or a browser whose sign-in to the video site is used when a trailer download is refused or needs a sign-in; the person's own account, so only at their request",
                           "trailers_per_run":"when trailers are turned on in kinds: the most an ordinary run downloads (0 = no limit); ./run trailers fetches all",
                           "upkeep":"a plain run, and the listener every hour, apply activity's safe repairs in Sonarr and Radarr; the listener alerts about what is left",
                           "replace_problems":"the person's standing yes: a wrong release may be rejected and a damaged library video fetched again (activity --reject / --redownload) without asking each time"}}
    if args.tidy or args.top_up or args.adopt_markers or args.details_done or args.quiet or args.notify or args.announce or args.after_run or args.assistant or args.daily_summary or args.upkeep or args.replace_problems or args.trailers_per_run is not None or args.trailer_sign_in or args.full_run_hours is not None:
        parser.error("Those options belong to auto")
    if args.mode=="kept":
        if sum(x is not None for x in (args.restore,args.forget,args.older_than))>1:
            parser.error("One of --restore, --forget or --older-than")
        return kept(args.restore,args.forget,args.confirm,args.older_than)
    if args.mode=="undo":
        return care.undo(this,config.get("roots"),config.get("thumb_folders"),args.run,args.confirm)
    if args.run or args.older_than is not None:
        parser.error("--run belongs to undo and --older-than to kept")
    if args.restore or args.forget:
        parser.error("--restore and --forget belong to kept")
    if args.mode=="match":
        library=roots or config.get("roots")
        number=args.tmdb or args.tvdb
        if not library or not args.target or not number:
            parser.error("match needs --target and --tmdb NUMBER (movie) or --tvdb NUMBER (show)")
        return execute(library,"fill",args.target,match=number,skip=config.get("skip"),auto=auto)
    if args.mode=="replace":
        library=roots or config.get("roots")
        kinds=list(dict.fromkeys(args.kind or ()))
        if not library or not args.target or len(kinds)!=1 or kinds[0]=="video-thumb":
            parser.error("replace needs --target and one --kind")
        if args.source and (kinds[0] not in REPLACE_FILES or not args.source.is_absolute() or args.source.stat().st_size>e.MAX_IMAGE_BYTES):
            parser.error("--source is an absolute picture file, for kinds: "+", ".join(REPLACE_FILES))
        fill_kind={"markers":"markers"}.get(kinds[0],kinds[0])
        if not args.source and fill_kind in (config.get("skip") or ()):
            parser.error("That kind is turned off (./run kinds), so Tag would not make it again")
        report=remove(library,kinds,(),args.target,args.confirm)
        if kinds[0] in REPLACE_FILES and args.source:   # only the title's own picture, not its seasons'
            pass
        if not args.confirm:
            report["note"]="Nothing was changed. With --confirm these files are moved to Tag's kept copies and made again"+(" from the picture given." if args.source else ".")
            return report
        if args.source and kinds[0]=="logo":
            again=execute(library,"install-logo",args.target,args.source,skip=config.get("skip"),auto=auto)
        elif args.source:
            again=execute(library,"install-art",args.target,args.source,skip=config.get("skip"),auto=auto,art_name=REPLACE_FILES[kinds[0]])
        else:
            again=execute(library,"markers" if kinds[0]=="markers" else "fill",args.target,skip=config.get("skip"),auto=auto)
        return {"action":"replace","removed":report["removed"],"kept":report.get("kept"),"made":again["summary"]["created"],
                "titles":again["titles"],"summary":again["summary"]}
    if args.mode=="tidy":
        library=roots or config.get("roots")
        if not library:
            return {"setup_required":True,"paths":"Movie and/or TV parent folders"}
        return more.tidy(this,library,args.target,args.confirm)
    if args.mode=="health":
        library=roots or config.get("roots")
        if not library:
            return {"setup_required":True,"paths":"Movie and/or TV parent folders"}
        return more.health(this,library)
    if args.mode=="library":
        return more.library(this,args.about or "summary",args.days or 30,args.language.lower(),config.get("roots") or {})
    if args.mode=="news":
        return more.news(this,args.days or 7)
    if args.mode=="request":
        if bool(args.tmdb)+bool(args.tvdb)+bool(args.find)!=1 or (args.find and not args.type):
            parser.error("request needs one of: --find NAME with --type movie|show, --tmdb NUMBER, --tvdb NUMBER")
        return more.request(this,args.find,args.type,args.tmdb,args.tvdb,args.profile,args.search,args.confirm and not args.find)
    if args.mode=="activity":
        if bool(args.import_id)+bool(args.reject_id)+bool(args.redownload)>1:
            parser.error("activity takes one of --import, --reject, --redownload at a time")
        report=mend.activity(this,args.confirm,args.import_id,args.reject_id,args.redownload)
        if args.confirm and (args.import_id or args.reject_id):
            inbox.remove(STATE,download=args.import_id or args.reject_id)   # judged: it leaves the inbox
        return report
    if args.mode=="inbox":
        if args.settled and args.leave:
            parser.error("inbox takes --settled or --leave, one item at a time")
        if args.leave:
            if not (args.why or "").strip():
                parser.error("--leave needs --why \"the reason\"")
            defer_notify=os.environ.get("TAG_INBOX_DEFER_NOTIFY")=="1"
            item=inbox.leave(STATE,args.leave,args.why.strip(),notify_pending=defer_notify,
                             suppress_download=bool(auto.get("upkeep")))
            if not item:
                parser.error("No inbox item has that id")
            if not defer_notify and not (item["kind"] == "download" and auto.get("upkeep")):
                care.alert(auto.get("notify"),"Tag: something needs you\n%s\n%s"%(item["about"],item["left"]["why"]))
        elif args.settled and not inbox.remove(STATE,args.settled):
            parser.error("No inbox item has that id")
        return inbox.listing(STATE,bool(auto.get("replace_problems")))
    if args.settled or args.leave or args.why:
        parser.error("--settled, --leave and --why belong to inbox")
    if args.auto or args.about or args.find or args.type or args.tmdb or args.tvdb or args.profile or args.search or args.import_id or args.reject_id or args.redownload:
        parser.error("Those options belong to tidy, library, request or activity")
    if args.mode=="upcoming":
        return upcoming(args.days or 7)
    if args.mode=="downloads":
        return downloads(args.days or 2)
    if args.days is not None:
        parser.error("--days belongs to upcoming, downloads, library and news")
    if args.mode in ("managers","listen","setup"):
        if roots or args.target or args.source or args.default or args.fast or args.folder or args.save or args.kind or args.confirm or args.off or args.on:
            parser.error(args.mode+" does not take those options")
        if args.mode=="setup":
            if args.done:
                save_config({**config,"interviewed":True})
            return setup_report()
        if args.mode=="managers":
            if args.sonarr or args.radarr or args.sabnzbd:
                chosen=dict(config.get("managers") or {})
                for name,value in (("sonarr",args.sonarr),("radarr",args.radarr),("sabnzbd",args.sabnzbd)):
                    if value and value.lower()=="off":
                        chosen.pop(name,None)
                    elif value:
                        if not re.fullmatch(r"https?://[^/\s?#]+(?:/[^\s?#]*)?",value):
                            parser.error("An address looks like http://192.168.1.10:8989")
                        chosen[name]=value.rstrip("/")
                save_config({**config,"managers":chosen})
            return {"managers":managers_report(),"listener":listen.status(STATE),
                    "note":"Tag reads from Sonarr, Radarr and SABnzbd; only request and activity change anything in Sonarr or Radarr, with --confirm. Each key goes in its key_file, one line, never in chat."}
        if not config.get("roots"):
            return {"setup_required":True,"paths":"Movie and/or TV parent folders"}
        secret=listen.token(os.environ.get("TAG_KEYS_DIR"),STATE)
        listen.serve(STATE,lambda:saved().get("roots") or {},BASE/"run",manager_imports,os.environ.get("TAG_KEYS_DIR"),args.port,
                     settings=lambda:saved().get("auto") or {},
                     notify=lambda text:care.alert((saved().get("auto") or {}).get("notify"),text),
                     heal=lambda:care.heal(this,secret,args.port),upkeep=lambda:mend.activity(this,True))
        return {"listener":"stopped"}
    if args.sonarr or args.radarr or args.sabnzbd or args.done:
        parser.error("--sonarr, --radarr and --sabnzbd belong to managers, --done to setup")
    if args.mode=="doctor":
        s=services()
        return {"visual_reader":visual.reader(),"tools":{t:shutil.which(t) for t in TOOLS},"keys_available":{k:bool(s.key(k)) for k in e.KEY_NAMES},
                "python":sys.version.split()[0],"configured":bool(config)}
    if args.mode=="photos":
        if roots or args.target or args.source or args.default or args.fast or args.confirm or args.kind:
            parser.error("photos takes --folder, --save and --workers")
        if args.save and not args.folder:
            parser.error("photos --save requires an explicit --folder")
        folders=args.folder or photos.configured(STATE)
        if not folders:
            return {"setup_required":True,"paths":"Photo folders, as repeatable --folder"}
        photo_roots=thumb_folders(folders)
        if any(p.is_relative_to(r) or Path(r).is_relative_to(p)
               for p in photo_roots for r in (config.get("roots") or {}).values()):
            parser.error("Photo folders must be outside the Movies and TV Shows folders")
        if args.save:
            photos.save_folders(STATE,photo_roots)
        progress=Progress("photos",{"folders":[str(p) for p in photo_roots]},None,kind="-photos")
        return photos.scan(photo_roots,STATE,os.environ.get("TMPDIR") or STATE,thumb_save,thumb_name,progress,args.workers)
    if args.mode=="metadata":
        if roots or args.target or args.source or args.default or args.fast or args.save or args.confirm or args.kind:
            parser.error("metadata takes --folder, --limit and --workers")
        folders=args.folder or config.get("thumb_folders")
        if not folders:
            return {"action":"metadata","setup_required":True,"paths":"Extra video folders (saved by thumbs --save)"}
        roots_extra=thumb_folders(folders)
        if any(p.is_relative_to(r) or Path(r).is_relative_to(p) for p in roots_extra for r in (config.get("roots") or {}).values()):
            parser.error("Metadata folders must be outside the Movies and TV Shows folders")
        if "nfo" in (config.get("skip") or ()):
            return {"action":"metadata","skipped":"NFO kind is off"}
        if args.limit is not None and args.limit<0:
            parser.error("--limit must be nonnegative")
        if not shutil.which("ffprobe"):
            raise ValueError("ffprobe is needed for metadata")
        dictionary=extra_nfo.load(STATE/"extra-nfo-dictionary.json",{})
        command=(config.get("auto") or {}).get("after_run")
        rows=[]
        for root in roots_extra:
            key=hashlib.sha256(str(root).encode()).hexdigest()[:16]
            rows.append(extra_nfo.scan(root,STATE/"extra-nfo"/(key+".json"),dictionary.get(str(root),{}),
                                       args.limit or 0,args.workers,lambda path:care.after_run(command,path)))
        return {"action":"metadata","folders":rows}
    if args.mode=="thumbs":
        if roots or args.target or args.source or args.default or args.fast:
            parser.error("thumbs takes only --folder and --save")
        folders=args.folder or config.get("thumb_folders")
        if not folders or (args.save and not args.folder):
            return {"setup_required":True,"paths":"Extra video folders for thumbnails, as --folder"}
        for folder in thumb_folders(folders):  # the libraries have their own artwork
            if any(folder.is_relative_to(r) or Path(r).is_relative_to(folder) for r in (config.get("roots") or {}).values()):
                parser.error("Thumbnail folders must be outside the Movies and TV Shows folders")
        if args.save:
            config={**config,"thumb_folders":[str(p) for p in thumb_folders(folders)]}
            temp=CONFIG.with_suffix(".new")
            temp.write_text(json.dumps(config,indent=2)+"\n")
            temp.replace(CONFIG)
        return thumbs(folders)
    if args.mode=="kinds":
        if roots or args.target or args.source or args.default or args.fast or args.folder or args.save or args.kind or args.confirm:
            parser.error("kinds takes only --off and --on")
        skip=(set(config.get("skip") or ())|set(args.off or ()))-set(args.on or ())
        extras=(set(config.get("extras") or ())|set(args.on or ()))-set(args.off or ())
        if args.off or args.on:
            config={**config,"skip":[k for k in FILL_KINDS if k in skip],"extras":[k for k in OPTIONAL_KINDS if k in extras]}
            temp=CONFIG.with_suffix(".new")
            temp.write_text(json.dumps(config,indent=2)+"\n")
            temp.replace(CONFIG)
        return {"kinds":{**{k:{"fill":k not in skip,"what":FILL_KINDS[k]} for k in FILL_KINDS},
                         **{k:{"fill":k in extras,"what":OPTIONAL_KINDS[k],"optional":True} for k in OPTIONAL_KINDS}},
                "note":"Kinds that are off are not made and not reported as missing. Files already in the library stay; use remove to delete them. Optional kinds are off until turned on."}
    if args.off or args.on:
        parser.error("--off and --on belong to kinds")
    if args.mode=="remove":
        if args.save or args.source or args.default or args.fast or not args.kind:
            parser.error("remove needs --kind (repeatable) and takes --movies, --tv, --target, --folder and --confirm")
        kinds=list(dict.fromkeys(args.kind))
        library=roots or config.get("roots") or {}
        folders=args.folder or config.get("thumb_folders") or []
        if (set(kinds)-{"video-thumb"} and not library) or ("video-thumb" in kinds and not folders):
            return {"setup_required":True,"paths":"Folders to remove from: --movies/--tv, or --folder for video-thumb"}
        return remove(library,kinds,folders,args.target,args.confirm,keep=not args.no_copy)
    if args.kind or args.confirm or args.no_copy:
        parser.error("--kind, --confirm and --no-copy belong to remove")
    if args.folder or args.save:
        parser.error("--folder and --save belong to thumbs or photos")
    if args.mode=="settings":
        return {**config,"photo_folders":photos.configured(STATE)} if config or photos.configured(STATE) else {"setup_required":True,"first_run":"Ask the first-run questions in SKILL.md (./run setup lists them)"}
    if args.mode=="configure":
        if not roots or not args.default or args.target or args.source:
            parser.error("Supply all desired roots and --default together")
        check_roots(roots)
        config={**{k:v for k,v in config.items() if k in ("thumb_folders","skip","extras","managers","interviewed","auto")},"roots":roots,"default":args.default}
        temp=CONFIG.with_suffix(".new")
        temp.write_text(json.dumps(config,indent=2)+"\n")
        temp.replace(CONFIG)
        return config
    if args.default or (roots and not args.mode):
        parser.error("Use configure to save a default, or specify a one-time action with paths")
    if args.target is not None and not args.mode:
        parser.error("Specify an action with --target")
    mode=args.mode or config.get("default")
    if args.limit is not None and mode!="trailers":
        parser.error("--limit belongs to trailers")
    if mode is not None and mode not in (*MODES,"install-logo","trailers"):
        parser.error("Invalid default action")
    roots=roots or config.get("roots")
    if not roots or not mode:
        return {"setup_required":True,"choose_default":MODES,"paths":"Movies and/or TV parent folders",
                "first_run":"Ask the first-run questions in SKILL.md (./run setup lists them)"}
    if mode=="install-logo":
        if not args.target or not args.source or not args.source.is_absolute() or args.source.stat().st_size>e.MAX_IMAGE_BYTES:
            parser.error("install-logo needs --target and an absolute --source PNG up to 20 MiB")
    elif args.source:
        parser.error("Use --source only with install-logo")
    between=None
    if args.mode is None and config.get("thumb_folders"):
        # A bare run does everything saved. Thumbnails come after details and artwork and before the slow markers.
        between=lambda report: report.__setitem__("thumbs",saved_thumbs(config["thumb_folders"]))
    return execute(roots,mode,args.target,args.source,fast=args.fast,workers=args.workers,full=args.full,between=between,skip=config.get("skip"),auto=auto,
                   extras=config.get("extras") or (),limit=args.limit if mode=="trailers" else None)


def saved_thumbs(folders):
    try:
        with (STATE/"lock-thumbs").open("a") as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                return {"skipped":"Thumbnails are already running"}
            return thumbs(folders)
    except (ValueError,OSError,e.TagError) as err:
        return {"error":str(err)}


def progress_snapshot():
    """Read the current lanes and listener without waiting for a library run."""
    result=progress_report()
    if progress_paths("-thumbs")[0].exists():
        result["thumbs"]=progress_report("-thumbs")
    if (STATE/"extra-nfo").is_dir():
        result["metadata"]=[]
        for receipt in sorted((STATE/"extra-nfo").glob("*.json")):
            try:
                row=json.loads(receipt.read_text())
                result["metadata"].append({k:v for k,v in row.items() if k!="failures"})
            except (OSError,ValueError):pass
    if progress_paths("-photos")[0].exists():
        result["photos"]=progress_report("-photos")
    if progress_paths("-priority")[0].exists():
        side=progress_report("-priority")
        if side.get("running"):
            result["priority"]=side   # a new import being handled beside the full run
    if "trailer" in (saved().get("extras") or ()):
        result["trailer_health"]=trailers.health(STATE)
    if progress_paths("-trailers")[0].exists():
        side=progress_report("-trailers")
        if side.get("running"):
            result["trailers_run"]=side   # ./run trailers, working beside whatever else is going
    if progress_paths("-markers")[0].exists():
        side=progress_report("-markers")
        if side.get("running"):
            result["markers_behind"]=side   # one show's markers, made behind everything else; nothing waits for it
    if (STATE/"listen.json").exists():
        result["listener"]=listen.status(STATE)
        if (STATE/"listener-paused").exists():
            result["listener"]["paused_since"]=(STATE/"listener-paused").read_text().strip()
    try:   # what the run's first step found in Sonarr and Radarr
        found=json.loads((STATE/"activity.json").read_text())
        result["activity"]={"checked":found.get("checked"),"repairs":found.get("repairs"),"problem":found.get("problem"),
                            "needs_attention":[{"in":name,**row} for name in MANAGERS for row in (found.get(name) or {}).get("needs_attention") or ()]}
    except (OSError,ValueError):
        pass
    if inbox.counts(STATE):
        result["inbox"]=inbox.counts(STATE)   # left by the listener for an assistant or the person
    return result


if __name__=="__main__":
    os.umask(0o077)
    STATE.mkdir(exist_ok=True)
    if sys.argv[1:]==["progress"]:  # answered without the lock, so a run in progress is not disturbed
        print(json.dumps(progress_snapshot(),ensure_ascii=False,indent=2))
        sys.exit(0)
    if sys.argv[1:2]==["health-card"]:
        # A standalone read-only path: never enter the media/repair/notification flow below.
        import health_card
        sys.exit(health_card.main(sys.modules[__name__], sys.argv[2:]))
    if sys.argv[1:]==["stop"]:  # asks a run to end cleanly before its next title
        (STATE/"stop-request").write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        print(json.dumps({"stop":"requested","note":"The run ends after the title it is working on"},indent=2))
        sys.exit(0)
    if sys.argv[1:2] in (["managers"],["listen"],["setup"],["upcoming"],["downloads"],["health"],["library"],["news"],["request"],["activity"],["undo"],["kinds"],["inbox"]) or (sys.argv[1:2]==["auto"] and "--details-done" not in sys.argv) or sys.argv[1:] in (["settings"],["doctor"],["kept"]):  # they need no library lock, so they answer during a run too
        try:
            print(json.dumps(main(),ensure_ascii=False,indent=2))
        except (ValueError,OSError,e.TagError) as err:
            sys.exit("The listener is already running or its port is taken" if sys.argv[1:2]==["listen"] else str(err))
        sys.exit(0)
    try:
        # Thumbnails for extra folders touch nothing a library run uses, so they have their own lock.
        # Markers made behind everything else have their own lock too: they never hold up a run, an import or trailers.
        # So does a run that only makes markers, however it was started, and so does ./run trailers: it only adds
        # trailer.mp4 files, so it starts at once whatever else is going and waits only for another trailer download.
        behind="--background" in sys.argv or (sys.argv[1:2]==["markers"] and "--priority" not in sys.argv)
        fetching=sys.argv[1:2]==["trailers"]
        extra=sys.argv[1] if sys.argv[1:2] in (["thumbs"],["photos"],["metadata"]) else None
        with (STATE/("lock-"+extra if extra else "lock-markers" if behind else "lock-trailers" if fetching else "lock")).open("a") as lock, (STATE/"lock-priority").open("a") as side:
            try:
                if fetching:
                    if not free("lock-trailers"):
                        progress_paths("-trailers")[0].write_text(json.dumps({"action":"trailers","target":None,"started":time.time(),"updated":time.time(),
                            "stage":"waiting for another run's trailer downloads to end","done":0,"total":None,"created":0,"issues":0,"current":None,"recent":[]}))
                    claim(lock,1800)
                    SIDE,KIND,TRAILER_LANE=True,"-trailers",lock
                else:
                    claim(lock)
                if behind:
                    SIDE,KIND,LANE=True,"-markers",lock
                elif not fetching and not extra:
                    MAIN_LOCK=lock
            except OSError:
                if "--priority" not in sys.argv:
                    raise OSError(BUSY) from None
                # A full run is going. One priority run at a time may work beside it, on its one title.
                try:
                    fcntl.flock(side,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except OSError:
                    raise OSError(BUSY) from None
                SIDE,KIND=True,"-priority"
            if not extra and not SIDE:
                (STATE/"stop-request").unlink(missing_ok=True)  # an old request must not end a new run
            woke=wake_listener() if not sys.argv[1:] else None
            upkeep=None
            if not sys.argv[1:] and (saved().get("auto") or {}).get("upkeep") and managers():  # a plain run looks after the apps first
                try:
                    upkeep=mend.activity(sys.modules[__name__],True)
                except Exception as err:
                    upkeep={"action":"activity","problem":str(err)[:160]}
                # Saved at once, so progress shows it while the run is still going: a full run can take hours.
                (STATE/"activity.json").write_text(json.dumps({"checked":time.strftime("%Y-%m-%d %H:%M:%S"),**upkeep},ensure_ascii=False))
            result=main()
            # Whatever keeps its own list of the library is told to look again: after every run but one that only reads.
            # A thumbnail run handles its own per-folder catalog updates, including
            # new videos that already have a thumbnail. Photos stay quiet.
            idle=result.get("action") in ("photos","thumbs","metadata")
            if not idle and (sys.argv[1:2] or [saved().get("default")])[0] not in ("audit","configure","doctor","settings","kept"):
                # A run for one title says which (TAG_TARGET), so the command can ask for a look at that one folder.
                aim=next((a.split("=",1)[1] if "=" in a else b for a,b in zip(sys.argv[1:],sys.argv[2:]+[None]) if a=="--target" or a.startswith("--target=")),None)
                care.after_run((saved().get("auto") or {}).get("after_run"),aim)
            if upkeep:
                result["activity"]=upkeep
            if not sys.argv[1:] and inbox.counts(STATE):
                result["inbox"]=inbox.counts(STATE)   # a plain run ends with what the listener left to judge
            if woke:
                result["listener_note"]="The listener "+woke
            print(json.dumps(result,ensure_ascii=False,indent=2))
            if result.get("summary",{}).get("issues"):
                sys.exit(1)
    except (ValueError,OSError,e.TagError) as err:
        sys.exit(str(err))
