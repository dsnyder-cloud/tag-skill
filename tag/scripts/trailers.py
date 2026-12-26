"""Optional: a title's trailer saved beside it as trailer.mp4, from the link its NFO already holds.

The link stays in the NFO. Only YouTube and Vimeo links are followed. Prefer the best source resolution up to
1080p, then convert only incompatible codecs to H.264/AAC MP4. Nothing is ever replaced."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from xml.etree import ElementTree as ET

NAME = "trailer.mp4"
VIDEO = (".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi")
RETRY = 7 * 86400          # a trailer that could not be had is asked for again after a week
ACCESS_RETRY = 15 * 60      # a local sign-in failure is not a missing trailer
PAUSE = 4                  # seconds between downloads, to stay a polite visitor
LONGEST = 900              # seconds: longer than this is a feature, not a trailer
BLOCKED = ("sign in to confirm", "not a bot", "http error 429", "too many requests", "rate-limit", "rate limit")
FORMAT = "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
FORMAT_SORT = "height,vcodec:h264,acodec:aac"


def video_link(text):
    """A link yt-dlp may be given, or None. NFO text is not trusted: only YouTube and Vimeo addresses are built."""
    text = str(text or "").strip()
    found = re.search(r"plugin\.video\.youtube/(?:play/)?\?(?:.*&)?(?:videoid|video_id)=([A-Za-z0-9_-]{11})(?:&|$)", text)
    if found:
        return "https://www.youtube.com/watch?v=" + found.group(1)
    found = re.search(r"plugin\.video\.vimeo/play/\?video_id=(\d{6,12})$", text)
    if found:
        return "https://vimeo.com/" + found.group(1)
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return None
    host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host == "youtu.be" and re.fullmatch(r"/[A-Za-z0-9_-]{11}", parts.path):
        return "https://www.youtube.com/watch?v=" + parts.path[1:]
    if host in ("youtube.com", "youtube-nocookie.com"):
        number = (urllib.parse.parse_qs(parts.query).get("v") or [""])[0] if parts.path == "/watch" else (re.fullmatch(r"/embed/([A-Za-z0-9_-]{11})", parts.path) or [None, ""])[1]
        return "https://www.youtube.com/watch?v=" + number if re.fullmatch(r"[A-Za-z0-9_-]{11}", number or "") else None
    if host in ("vimeo.com", "player.vimeo.com"):
        found = re.fullmatch(r"(?:/video)?/(\d{6,12})", parts.path)
        return "https://vimeo.com/" + found.group(1) if found else None
    return None


def nfo_link(path):
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    for element in root.findall("trailer"):
        link = video_link(element.text)
        if link:
            return link
    return None


def has_trailer(folder):
    """A trailer the person or another program already put there counts: trailer.* or <anything>-trailer.*"""
    try:
        names = [x.name for x in os.scandir(folder) if x.is_file()]
    except OSError:
        return True   # a folder that cannot be read gets nothing
    return any(Path(n).suffix.lower() in VIDEO and re.search(r"(?i)(?:^|[ ._-])trailer$", Path(n).stem) for n in names if not n.startswith("."))


def tools():
    """(yt-dlp, node or None), or (None, None) when the downloader is not installed."""
    return shutil.which("yt-dlp"), shutil.which("node")


def probe(path):
    """(video codec, audio codec, seconds) of a file, read with ffprobe."""
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=120)
    data = json.loads(out.stdout or "{}")
    kinds = {s.get("codec_type"): s.get("codec_name") for s in data.get("streams") or ()}
    return kinds.get("video"), kinds.get("audio"), float((data.get("format") or {}).get("duration") or 0)


BROWSERS = ("chrome", "firefox", "safari", "edge", "brave", "chromium", "vivaldi", "opera")
SIGN_IN = BLOCKED + ("sign in", "log in", "login required", "age")   # refusals a signed-in browser gets past


def browser_access_problem(reason):
    """A browser sign-in failure is shared infrastructure, not a missing video."""
    text = str(reason or "").lower()
    return any(term in text for term in (
        "cookies database", "could not copy chrome", "could not copy chromium",
        "could not decrypt", "keychain", "browser sign-in or filesystem permission denied",
    ))


def health(state):
    """Read aggregate trailer receipts without opening media or exposing URLs/paths."""
    try:
        known = json.loads((Path(state) / "trailers.json").read_text())
    except (OSError, ValueError):
        known = {}
    try:
        incident = json.loads((Path(state) / "trailer-health.json").read_text())
    except (OSError, ValueError):
        incident = {}
    rows = [v for v in known.values() if isinstance(v, dict)]
    pending = sum(browser_access_problem(v.get("why")) for v in rows)
    if pending and not incident:
        incident = {"problem": "Browser sign-in access is unavailable", "legacy": True}
    return {"saved": sum(bool(v.get("done")) for v in rows),
            "no_link": sum(bool(v.get("none")) for v in rows),
            "failed": sum(bool(v.get("why")) for v in rows),
            "browser_retry_pending": pending,
            **incident}


def download(link, work, run=subprocess.run, browser=None):
    """The downloaded file's path, or a sentence saying why there is none.
    browser: use that browser's sign-in to the video site (the person's own choice; never on by itself)."""
    program, node = tools()
    command = [program, "--no-playlist", "--no-progress", "--quiet", "--no-warnings", "--ignore-config", "--no-cache-dir",
               "--socket-timeout", "30", "--retries", "2", "--match-filter", "duration<=%d & !is_live" % LONGEST, "--max-filesize", "700M",
               "-f", FORMAT, "-S", FORMAT_SORT, "--format-sort-force", "--merge-output-format", "mkv", "--remux-video", "mkv",
               "-o", str(Path(work) / "source.%(ext)s")]
    if node:
        command += ["--js-runtimes", "node:" + node]
    if browser in BROWSERS:
        command += ["--cookies-from-browser", browser]
    try:
        done = run(command + [link], capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return None, "the download took too long"
    source = Path(work) / "source.mkv"
    if done.returncode or not source.is_file() or not source.stat().st_size:
        said = (done.stderr or done.stdout or "").strip().splitlines()
        return None, re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?(\S+:\s*)?", "", said[-1])[:160] if said else "no playable source of 15 minutes or less"
    made = Path(work) / "trailer.mp4"
    try:
        video, audio, seconds = probe(source)
        if not video or not 5 <= seconds <= LONGEST:
            return None, "the source was not a playable trailer"
        convert = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
                   "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy" if video == "h264" else "libx264"]
        if video != "h264":
            convert += ["-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18"]
        convert += ["-c:a", "copy" if audio in ("aac", None) else "aac", "-movflags", "+faststart", str(made)]
        finished = run(convert, capture_output=True, text=True, timeout=900)
        if finished.returncode or not made.is_file() or not made.stat().st_size:
            return None, "could not create a compatible H.264/AAC trailer"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, "could not verify or convert the trailer"
    return made, ""


def place(made, folder):
    """Move the finished file in whole or not at all; never over a trailer that appeared meanwhile. True when placed."""
    target, part = Path(folder) / NAME, Path(folder) / (".tag-" + os.urandom(6).hex() + ".tmp")
    try:
        shutil.copyfile(made, part)
        if has_trailer(folder):
            return False
        os.rename(part, target)
        return True
    finally:
        try:
            part.unlink()
        except OSError:
            pass


def fetch(titles, state, limit=None, stopped=lambda: False, note=lambda **k: None, sleep=time.sleep, get=download, check=probe, now=time.time, browser=None, prefer=None):
    """titles: [(title folder, its NFO path)]. Saves each missing trailer its NFO links to. Returns the report part.
    browser: when the site asks for a sign-in or turns downloads away, try again with that browser's sign-in,
    and keep using it for the rest of this run once that was needed twice in a row."""
    signed = [0, False]   # refusals in a row that the sign-in got past; True once it is used from the start
    report = {"saved": [], "not_available": [], "waiting": 0}
    if not tools()[0]:
        report["setup_required"] = "Trailers need the downloader: run ./trailer-tools-mac.sh in the skill's folder once"
        return report
    memory = Path(state) / "trailers.json"
    try:
        known = json.loads(memory.read_text())
    except (OSError, ValueError):
        known = {}
    def remember():
        temp = memory.with_suffix(".new")
        temp.write_text(json.dumps(known, ensure_ascii=False))
        temp.replace(memory)
    health_file = Path(state) / "trailer-health.json"
    try:
        incident = json.loads(health_file.read_text())
    except (OSError, ValueError):
        incident = {}
    def keep_health(value):
        temp = health_file.with_suffix(".new")
        temp.write_text(json.dumps(value))
        temp.replace(health_file)
    if incident.get("problem") and now() < incident.get("retry_after", 0):
        report["paused"] = incident["problem"]
        return report
    refused = []
    for folder, nfo in titles:
        if stopped():
            break
        folder = str(folder)
        try:
            version = str(os.stat(nfo).st_mtime_ns)
        except OSError:
            continue
        old = known.get(folder) or {}
        retry = ACCESS_RETRY if browser_access_problem(old.get("why")) else RETRY
        if old.get("nfo") == version and (old.get("done") or old.get("none") or now() - old.get("tried", 0) < retry):
            continue   # nothing has changed since Tag last looked
        if has_trailer(folder):
            known[folder] = {"nfo": version, "done": True}
            continue
        link = nfo_link(nfo)
        if not link:
            known[folder] = {"nfo": version, "none": True}
            continue
        if limit is not None and len(report["saved"]) >= limit:
            report["waiting"] += 1
            continue
        note(current=Path(folder).name)
        preferred = prefer(nfo, link) if prefer else link
        preferred = video_link(preferred) or link
        def attempt(work, browser=None):
            result, why = get(preferred, work, browser=browser) if browser else get(preferred, work)
            # A vanished alternate is not a reason to lose the original. Do not multiply
            # shared access/refusal errors, and let age-restricted red-band use sign-in first.
            if not result and preferred != link and not browser_access_problem(why) and not any(word in why.lower() for word in (SIGN_IN if not browser else BLOCKED)):
                for part in Path(work).iterdir():
                    if part.is_file():
                        part.unlink()
                return get(link, work, browser=browser) if browser else get(link, work)
            return result, why
        with tempfile.TemporaryDirectory(prefix="tag-trailer-") as work:
            made, why = attempt(work, browser=browser) if signed[1] else attempt(work)
            if not made and browser and not signed[1] and any(word in why.lower() for word in SIGN_IN):
                for old in Path(work).iterdir():
                    old.unlink()
                made, again = attempt(work, browser=browser)
                why = why if made else again
                signed[0] = signed[0] + 1 if made else 0
                signed[1] = signed[0] >= 2
                if made:
                    report["signed_in"] = report.get("signed_in", 0) + 1
            elif made and signed[1]:
                report["signed_in"] = report.get("signed_in", 0) + 1
            elif made:
                signed[0] = 0
            if not made and browser and browser_access_problem(why):
                # Do not turn one local permissions incident into dozens of permanent title failures.
                known[folder] = {"nfo": version, "tried": now(), "why": "Browser sign-in or filesystem permission denied"}
                incident = {"problem": "Browser sign-in access is unavailable",
                            "since": incident.get("since", now()), "last_failed": now(),
                            "attempts": incident.get("attempts", 0) + 1, "retry_after": now() + ACCESS_RETRY}
                keep_health(incident)
                remember()
                report["paused"] = incident["problem"]
                report["waiting"] += 1
                break
            if made:
                video, audio, seconds = check(made)
                if video != "h264" or audio not in ("aac", None) or not 5 <= seconds <= LONGEST:
                    made, why = None, "the download was not a playable H.264 trailer"
            if made and place(made, folder):
                if incident.get("problem") and (signed[0] or signed[1]):
                    incident = {"last_recovered": now()}
                    keep_health(incident)
                report["saved"].append(str(Path(folder) / NAME))
                known[folder] = {"nfo": version, "done": True}
                note(saved=str(Path(folder) / NAME))
                refused = []
            elif made:
                known[folder] = {"nfo": version, "done": True}
            else:
                known[folder] = {"nfo": version, "tried": now(), "why": why}
                report["not_available"].append({"title": Path(folder).name, "why": why})
                refused = refused + [folder] if any(word in why.lower() for word in BLOCKED) else []
        remember()
        if len(refused) >= 3:
            report["paused"] = "The video site is turning downloads away for now; the rest are left for the next run"
            for name in refused:   # these were refused, not missing: ask again next run
                known.pop(name, None)
            break
        sleep(PAUSE)
    remember()
    if report["waiting"] and limit is not None and not report.get("paused"):
        report["note"] = "%d more trailer(s) are left for the next run (at most %d a run; ./run trailers fetches them all now)" % (report["waiting"], limit)
    return report
