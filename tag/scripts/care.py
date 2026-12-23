"""Tag looking after itself: quiet hours, alerts, the webhook address in Sonarr and Radarr, and undoing a run."""
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request


def quiet_spec(text):
    """"22:00-07:30" as (start, end) in minutes of the day, or None."""
    try:
        first, second = str(text).split("-")
        out = []
        for part in (first, second):
            hours, minutes = part.strip().split(":")
            hours, minutes = int(hours), int(minutes)
            if not (0 <= hours < 24 and 0 <= minutes < 60):
                return None
            out.append(hours * 60 + minutes)
        return tuple(out) if out[0] != out[1] else None
    except (ValueError, AttributeError):
        return None


def quiet_until(text, now=None):
    """The time (epoch) the current quiet period ends, or None when it is not quiet now."""
    spec = quiet_spec(text)
    if not spec:
        return None
    now = time.time() if now is None else now
    local = time.localtime(now)
    minute = local.tm_hour * 60 + local.tm_min
    start, end = spec
    inside = start <= minute < end if start < end else (minute >= start or minute < end)
    if not inside:
        return None
    left = (end - minute) % 1440
    return now - local.tm_sec + left * 60


def alert(command, text):
    """Hand one message to the person's own alert command (the text is its last argument). True when it worked."""
    if not command:
        return None
    try:
        argv = shlex.split(command)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable   # the interpreter Tag itself runs on is known to work where Tag works
        return subprocess.run(argv + [text], capture_output=True, timeout=90).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def after_run(command, target=None, start=subprocess.Popen):
    """Start the person's own command once a run that may have written files has ended, and don't wait for it: for
    whatever keeps its own list of the library (a media player's catalog) and should look again now. True when started.
    A run for one title (--target) says which in the command's environment, TAG_TARGET: the title's folder, so the
    command can have that one folder looked at instead of the whole library. A run of everything leaves it out."""
    if not command:
        return None
    try:
        argv = shlex.split(command)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable
        about = {k: v for k, v in os.environ.items() if k != "TAG_TARGET"}
        if target:
            about["TAG_TARGET"] = str(target)
        start(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=about)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def my_address(url):
    """This computer's address as the manager at url sees it."""
    parts = urllib.parse.urlsplit(url)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((parts.hostname, parts.port or 80))
        return probe.getsockname()[0]


def heal(t, token, port):
    """Point Tag's own webhook in Sonarr and Radarr at this computer's current address. Returns the names changed.
    Only the connection whose address ends in Tag's own secret is touched."""
    changed = []
    for name in ("sonarr", "radarr"):
        if name not in t.managers():
            continue
        url, key = t.managers()[name]
        for row in t.manager_get(name, "/api/v3/notification"):
            for field in row.get("fields") or []:
                value = field.get("value")
                if field.get("name") == "url" and isinstance(value, str) and value.endswith("/tag/" + token):
                    want = "http://%s:%d/tag/%s" % (my_address(url), port, token)
                    if value != want:
                        field["value"] = want
                        request = urllib.request.Request(url + "/api/v3/notification/%d?forceSave=true" % row["id"], data=json.dumps(row).encode(), method="PUT",
                                                         headers={"X-Api-Key": key, "Content-Type": "application/json", "Accept": "application/json"})
                        with urllib.request.urlopen(request, timeout=60) as answer:
                            answer.read()
                        changed.append(name)
    return changed


def runs(t):
    """The runs recorded in Tag's journal of files it made, oldest first: [{"run", "action", "target", "files": [paths]}]."""
    out, current = [], None
    try:
        lines = (t.STATE / "journal.log").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        at, _, rest = line.partition("\t")
        try:
            at = float(at)
        except ValueError:
            continue
        if rest.startswith("#run "):
            action, _, target = rest[5:].partition("\t")
            current = {"run": time.strftime("%Y%m%dT%H%M%S", time.localtime(at)), "action": action, "target": target or None, "files": []}
            out.append(current)
        elif rest:
            if current is None or (current["action"] == "earlier" and at - current["last"] > 1800):
                current = {"run": time.strftime("%Y%m%dT%H%M%S", time.localtime(at)), "action": "earlier", "target": None, "files": []}
                out.append(current)
            current["last"] = at
            current["files"].append(rest)
    return out


def undo(t, roots, extra, run=None, confirm=False):
    """List the runs that made files, or remove what one run made. Removed files go to Tag's kept copies first."""
    found = runs(t)
    if not run:
        return {"action": "undo", "runs": [{"run": r["run"], "what": r["action"], "target": r["target"], "files": len(r["files"])} for r in found[-30:]],
                "note": "Runs that made files, newest last. `undo --run NAME` lists that run's files; add --confirm to remove them."}
    chosen = [r for r in found if r["run"] == run]
    if not chosen:
        raise ValueError("No run with that name")
    bases = [Path(p) for p in list((roots or {}).values()) + list(extra or [])]
    there, gone, outside = [], 0, 0
    for name in dict.fromkeys(chosen[0]["files"]):
        path = Path(name)
        base = next((b for b in bases if b in path.parents), None)
        if base is None or path.suffix.lower() in t.e.VIDEO_EXTENSIONS:
            outside += 1
        elif not path.is_file() or path.is_symlink():
            gone += 1
        else:
            there.append((base, path))
    report = {"action": "undo", "run": run, "confirmed": bool(confirm), "found": len(there), "already_gone": gone, "outside_the_saved_folders": outside,
              "examples": [str(p) for _, p in there[:12]], "failed": []}
    if not confirm:
        report["note"] = "Nothing was removed. With --confirm these files are copied to Tag's kept copies and removed. A later run makes them again unless that kind is turned off or the title's match is corrected first."
        return report
    stamp, manifest, removed = time.strftime("%Y%m%dT%H%M%S"), [], 0
    for base, path in there:
        try:
            directory_fd = t.e.open_movie_directory(base, path.parent)
            try:
                t.keep_copy(stamp, manifest, path)
                os.unlink(path.name, dir_fd=directory_fd)
                removed += 1
            finally:
                os.close(directory_fd)
        except (OSError, ValueError, t.e.TagError) as err:
            report["failed"].append([str(path), str(err)])
    report["removed"] = removed
    if manifest:
        report["kept"] = {"set": stamp, "files": len(manifest), "note": "`kept --restore %s` puts them back" % stamp}
    return report
