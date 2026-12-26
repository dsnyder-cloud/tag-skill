"""Tag's optional listener. Sonarr and Radarr tell it (Connect > Webhook) that a file was imported;
it then runs Tag on that one title. It only runs while `./run listen` is running."""
import fcntl
import hashlib
import hmac
import http.server
import json
import os
import re
from pathlib import Path, PurePosixPath
import secrets
import subprocess
import sys
import threading
import time

import care
import inbox
import trailers

SETTLE = 90        # seconds to wait after an import before working on the folder
RETRY = 300        # wait before trying a folder again (another run is going, the share is away, the file is new)
CATCH_UP = 3600    # ask the managers what was imported, in case a message was lost
TRIES = 3         # alert threshold, never an expiry for retryable failures
ANNOUNCE_GAP = 6 * 3600   # a title announced once is not announced again for this long
PORT = 8793
FULL = "(full run)"   # the queue entry for a regular run of everything
MARKERS = "(markers) "   # queue entries for a show's skip markers, made after its details so other imports never wait for them
STILL = "still arriving"   # in a result: some episodes were being copied in and are left for the next turn
NEW = "the video is still new"
AWAY = "the folder is not there (is the media share connected?)"
ALERT_GAP = 6 * 3600   # the same problem is reported at most this often


def shares():
    """{mount point: address} for the network shares connected now (macOS)."""
    out = {}
    if sys.platform != "darwin":
        return out
    try:
        text = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in text.splitlines():
        source, found, rest = line.partition(" on ")
        place, bracket, kind = rest.rpartition(" (")
        if found and bracket and kind.startswith("smbfs") and source.startswith("//"):
            out[place] = "smb:" + source
    return out


def reconnect(address):
    """Ask macOS to connect a share again, with the sign-in it has saved."""
    if sys.platform != "darwin" or '"' in address or "\\" in address:
        return False
    try:
        return subprocess.run(["/usr/bin/osascript", "-e", 'mount volume "%s"' % address], capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def local_folder(roots, kind, remote):
    """The title folder on this computer for a manager's own path: same folder name, under the saved library."""
    name = PurePosixPath(str(remote or "").replace("\\", "/").rstrip("/")).name
    if not name or name in (".", "..") or name.startswith(".") or kind not in roots:
        return None
    return str(Path(roots[kind]) / name)


def hook_folder(roots, payload):
    """The folder a webhook message is about, or None when the message needs no work."""
    if not isinstance(payload, dict) or payload.get("eventType") != "Download":
        return None
    if isinstance(payload.get("series"), dict):
        return local_folder(roots, "tv", payload["series"].get("path"))
    if isinstance(payload.get("movie"), dict):
        return local_folder(roots, "movie", payload["movie"].get("folderPath") or payload["movie"].get("path"))
    return None


class Listener:
    def __init__(self, state, roots, run, imports, clock=time.time, settings=lambda: {}, notify=lambda text: None,
                 heal=lambda: [], shares=shares, reconnect=reconnect, later=None, upkeep=lambda: None, busy=lambda: False, taken=lambda: False,
                 helper=None):
        self.helper, self.asked = helper, 0
        self.deferred_checked = 0   # helper: starts the person's assistant on the inbox; asked: when the inbox was last looked at
        self.state = Path(state)
        self.taken = taken   # another run is making markers already: the listener's own wait
        self.upkeep, self.busy = upkeep, busy   # busy: another Tag run is working; markers stand back until it is done
        self.later, self.marking = later, None   # later: starts, checks and stops a markers run that works in the background
        self.settings, self.notify, self.heal, self.shares, self.reconnect = settings, notify, heal, shares, reconnect
        self.file, self.roots, self.run, self.imports, self.clock = Path(state) / "listen.json", roots, run, imports, clock
        self.lock = threading.Lock()
        try:
            self.data = json.loads(self.file.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("queue", {})      # folder: {"due": time, "tries": n}
        self.data.setdefault("handled", {})    # folder: when Tag last finished it
        self.data.setdefault("seen", 0)        # imports up to this time are dealt with
        self.data.setdefault("log", [])
        self.caught_up = 0
        self.cared_for = 0
        self.tick = self.clock()

    def save(self):
        temp = self.file.with_suffix(".new")
        temp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        temp.replace(self.file)

    def note(self, text):
        self.data["log"] = (self.data["log"] + [time.strftime("%Y-%m-%d %H:%M:%S ") + text])[-600:]   # long enough to look back over a busy day

    def alert(self, key, text):
        """Tell the person about a problem, the same one at most every six hours. Nothing happens without an alert command."""
        now = self.clock()
        with self.lock:
            sent = self.data.setdefault("alerts", {})
            attempts = self.data.setdefault("alert_attempts", {})
            if (key in sent and now - sent[key] < ALERT_GAP) or (key in attempts and now - attempts[key] < RETRY):
                return
            attempts[key] = now
        result = self.notify("Tag: " + text)
        with self.lock:
            if result:
                sent[key] = now
                attempts.pop(key, None)
            if result is not None:
                self.note(("alert sent: " if result else "alert could not be sent: ") + text.splitlines()[0][:120])
            self.save()

    def health_check(self, key, label, problem=None, suppress=False):
        """Persist consecutive failures for each recurring check; alert only after sustained failure."""
        alert_key = "health " + key
        with self.lock:
            health = self.data.setdefault("health_checks", {})
            if not problem:
                health.pop(key, None)
                self.data.setdefault("alerts", {}).pop(alert_key, None)
                self.data.setdefault("alert_attempts", {}).pop(alert_key, None)
                self.save()
                return
            row = health.setdefault(key, {"count": 0, "since": self.clock()})
            row.update(count=row["count"]+1, checked=self.clock(), reason=str(problem)[:160])
            count=row["count"]
            self.save()
        if count >= TRIES and not suppress:
            self.alert(alert_key, "%s has a sustained problem (%d consecutive checks)\n%s\nTag will keep checking." %
                       (label, count, str(problem)[:160]))

    def care(self):
        """Hourly: keep Tag's webhook pointing at this computer, remember the shares, send the daily summary."""
        try:
            changed = self.heal()
            self.health_check("webhook", "Manager webhook check")
            if changed:
                with self.lock:
                    self.note("this computer's address changed; updated the webhook in " + " and ".join(changed))
        except Exception as err:
            with self.lock:
                self.note("could not check the webhook address: " + str(err)[:100])
            self.health_check("webhook", "Manager webhook check", type(err).__name__,
                              suppress=bool(self.data.get("managers_away")))
        mounted = self.shares()
        roots = [str(v) for v in self.roots().values()]
        with self.lock:
            known = self.data.setdefault("shares", {})
            for place, address in mounted.items():
                if any(root == place or root.startswith(place + "/") for root in roots):
                    known[place] = address
            self.save()
        # An optional trailer fetch can fail independently of details/artwork.
        try:
            trailer_enabled = "trailer" in (json.loads((self.state / "local.json").read_text()).get("extras") or ())
        except (OSError, ValueError):
            trailer_enabled = False
        if trailer_enabled:
            trailer_status = trailers.health(self.state)
            self.health_check("trailers", "Trailer downloads", trailer_status.get("problem"))
        self.mend()
        if self.settings().get("upkeep"):
            self.look_after()
        command_set = self.settings().get("notify")
        if command_set and self.data.get("hello") != command_set:
            if self.notify("Tag: alerts are on\nThis is the one-time test. From now on Tag writes here only when something goes wrong"
                           + (", plus the daily summary." if self.settings().get("daily_summary") else ".")):
                with self.lock:
                    self.data["hello"] = command_set
                    self.note("alert test sent")
                    self.save()
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        if command_set and self.settings().get("daily_summary") and self.data.get("summary_day") != today and time.localtime(self.clock()).tm_hour >= 8:
            first = "summary_day" not in self.data
            with self.lock:
                self.data["summary_day"] = today
                day = [line for line in self.data["log"] if self.clock() - time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S")) < 86400]
                self.save()
            if not first:
                done = sum(" done: " in line for line in day)
                failed = sum(" gave up: " in line for line in day)
                self.notify("Tag: daily summary\nIn the last 24 hours: %d import(s) handled, %d problem(s)%s." % (
                    done, failed, ", %d waiting" % len(self.data["queue"]) if self.data["queue"] else ""))

    def look_after(self):
        """Hourly, when the person turned upkeep on: the safe repairs in Sonarr and Radarr, and an alert about what is left."""
        try:
            report = self.upkeep() or {}
        except Exception as err:
            with self.lock:
                self.note("could not check Sonarr and Radarr: " + str(err)[:100])
            self.health_check("upkeep", "Sonarr/Radarr upkeep", type(err).__name__,
                              suppress=bool(self.data.get("managers_away")))
            return
        self.health_check("upkeep", "Sonarr/Radarr upkeep")
        for name in ("sonarr", "radarr", "sabnzbd"):
            part = report.get(name)
            if not isinstance(part, dict):continue
            problem = part.get("problem")
            self.health_check(name+"-check",name.capitalize()+" check",
                              (str(problem)[:160] if problem else None),
                              suppress=bool(self.data.get("managers_away")) and name in ("sonarr","radarr"))
            if not problem:
                issues = part.get("health") or []
                db = bool(part.get("database_locked_lately"))
                description = ("%d health warning(s)%s; see Tag activity" %
                               (len(issues), ", recent database lock errors" if db else "")) if issues or db else None
                self.health_check(name+"-health",name.capitalize()+" health",description)
        inbox.downloads(self.state, report, self.clock())   # only genuine judgement cases, never an ongoing native retry
        now = self.clock()
        with self.lock:
            pending = self.data.setdefault("download_review", {})
            for name in ("sonarr", "radarr"):
                part = report.get(name)
                if not isinstance(part, dict) or part.get("problem"):
                    continue                 # failed check cannot establish that a case was settled
                current = {}
                for kind in ("needs_attention", "rescan_pending", "retry_pending"):
                    for row in part.get(kind) or ():
                        ident = row.get("id") or row.get("release")
                        if ident:
                            current[name + ":" + str(ident)] = kind
                for key in list(pending):
                    if key.startswith(name + ":") and key not in current:
                        del pending[key]
                for key, kind in current.items():
                    row = pending.setdefault(key, {"count": 0, "since": now})
                    if not row["count"] or now - row.get("checked", 0) >= RETRY:
                        row.update(count=row["count"]+1, checked=now)
                    row["kind"] = kind
            self.data["repair_pending"] = bool(pending)
            escalated = [key for key, row in pending.items() if row["count"] >= TRIES and not row.get("notified")]
            if report.get("repairs"):
                self.note("upkeep: %d repair(s) in Sonarr and Radarr" % report["repairs"])
            for name in ("sonarr", "radarr"):
                if (report.get(name) or {}).get("rescan_started"):
                    self.note("upkeep: targeted series rescan started")
            self.save()
        if escalated:
            # One notification for a set of newly sustained cases. An assistant
            # deferring one item cannot make the listener immediately email it.
            key = "download-review " + hashlib.sha256("|".join(sorted(escalated)).encode()).hexdigest()
            self.alert(key, "%d download(s) still unresolved after %d checks need a look\nTag will keep retrying automatic repairs. See them with: activity" % (len(escalated), TRIES))
            with self.lock:
                if key in self.data.get("alerts", {}):
                    for ident in escalated:
                        if ident in pending:
                            pending[ident]["notified"] = True
                    self.save()

    def mend(self):
        """Connect a media share again when a saved library folder has gone missing. True when one came back."""
        roots = [str(v) for v in self.roots().values()]
        back = False
        for place, address in list((self.data.get("shares") or {}).items()):
            if not any(root == place or root.startswith(place + "/") for root in roots) or os.path.ismount(place):
                continue
            if self.clock() - self.data.setdefault("mended", {}).get(place, 0) < 600:
                continue
            self.data["mended"][place] = self.clock()
            ok = self.reconnect(address)
            back = back or ok
            with self.lock:
                self.note(("connected the share again: " if ok else "could not connect the share: ") + place)
                self.save()
        return back

    def add(self, folder, delay=SETTLE, tries=0, why="import"):
        with self.lock:
            entry = self.data["queue"].get(folder) or {"tries": tries}
            due = self.clock() + delay
            # More episodes of a show that is already waiting do not push its turn back: what has settled is worked on,
            # and Tag leaves an episode that is still being copied for the next turn.
            waiting = folder in self.data["queue"] and self.data.get("working") != folder
            entry["due"] = min(due, entry["due"]) if waiting else due
            entry["tries"] = max(entry.get("tries", 0), tries)
            self.data["queue"][folder] = entry
            if not tries:
                self.note("queued (%s): %s" % (why, folder))
            self.save()

    def catch_up(self):
        """Queue what the managers imported since the last look. Nothing is queued the first time."""
        now = self.clock()
        self.caught_up = now
        with self.lock:
            since = self.data["seen"]
        if not since:
            with self.lock:
                self.data["seen"] = now
                self.save()
            return
        try:
            found = self.imports(since - 60)   # [(kind, manager's folder, time)]
        except Exception as err:  # the manager is away; ask again later
            with self.lock:
                self.note("could not ask the managers: " + str(err)[:120])
                self.data["managers_away"] = self.data.get("managers_away", 0) + 1
                self.data.setdefault("managers_away_since", now)
                away = self.data["managers_away"]
                self.save()
            if away >= 3:
                self.alert("managers", "Sonarr or Radarr has not answered for %d consecutive checks\n%s\nTag will retry every five minutes and catch up on missed imports." % (away, str(err)[:160]))
            return
        recovering = bool(self.data.get("managers_away"))
        self.data["managers_away"] = 0
        self.data.pop("managers_away_since", None)
        if recovering:
            with self.lock:
                self.note("manager connection recovered; checking missed imports")
                self.data.setdefault("alerts", {}).pop("managers",None)
                self.data.setdefault("alert_attempts", {}).pop("managers",None)
        roots = self.roots()
        for kind, remote, at in found:
            folder = local_folder(roots, kind, remote)
            if folder and at > self.data["handled"].get(folder, 0) and folder not in self.data["queue"]:
                self.add(folder, why="catch-up")
        with self.lock:
            self.data["seen"] = now
            self.data["handled"] = {k: v for k, v in self.data["handled"].items() if now - v < 3 * 86400}
            self.save()

    def step(self):
        """One turn of the worker: catch up when due, then run Tag on one folder that is ready."""
        now = self.clock()
        woke = now - self.tick > 120   # the computer slept
        self.tick = now
        # Retry history lookups while the managers are away, without running hourly
        # maintenance more often than intended. The saved watermark only advances
        # after a successful response, so missed webhooks remain recoverable.
        recovered = False
        interval = RETRY if self.data.get("managers_away") else CATCH_UP
        if woke or now - self.caught_up > interval:
            was_away = bool(self.data.get("managers_away"))
            self.catch_up()
            recovered = was_away and not self.data.get("managers_away")
        care_interval = RETRY if self.data.get("repair_pending") or any(not key.endswith("-health") for key in self.data.get("health_checks",{})) else CATCH_UP
        if woke or recovered or now - self.cared_for > care_interval:
            self.cared_for = now
            self.care()
        hours = self.settings().get("full_run_hours") or 0
        with self.lock:
            last = self.data.setdefault("full_run", now)   # counted from when the listener first saw the setting
        if hours and now - last >= hours * 3600 and FULL not in self.data["queue"]:
            with self.lock:
                self.data["full_run"] = now
            self.add(FULL, delay=0, why="regular run")
        if self.marking:
            result = self.later.poll()
            if result:
                self.marked(*result)
        if now - self.deferred_checked >= 60:
            self.deferred_checked=now
            self.notify_deferred()
        self.offer(now)
        busy = bool((self.marking or any(key.startswith(MARKERS) for key in self.data["queue"])) and self.busy())
        with self.lock:
            due = sorted((entry["due"], folder) for folder, entry in self.data["queue"].items() if entry["due"] <= now)
            ready = [row for row in due if not row[1].startswith(MARKERS)]
            if busy and self.marking:   # markers always come last: a run that started meanwhile gets the computer to itself
                self.pause_markers(now, "another run")
            if not ready:
                # Nothing new to fill in and nothing else running: markers for one show at a time, behind everything.
                waiting = [row[1] for row in due if row[1].startswith(MARKERS)]
                if waiting and not self.marking and self.later and not busy and not self.taken():
                    if Path(waiting[0][len(MARKERS):]).is_dir():
                        self.marking = waiting[0]
                        self.later.start(waiting[0][len(MARKERS):])
                    else:
                        self.data["queue"][waiting[0]]["due"] = now + RETRY
                return None
            folder = ready[0][1]
            if self.marking == MARKERS + folder:   # the same show: its new episodes get their details first
                self.pause_markers(now)
            entry = self.data["queue"][folder]
            self.data["working"] = folder
            self.save()
        began = self.clock()
        outcome, detail = self.run(folder)   # ("done" | "later" | "failed", text)
        if outcome == "later" and detail == "busy" and self.marking and folder != FULL:
            # Markers for another show carry on beside an import, unless a full run is going too: then the import goes first.
            with self.lock:
                self.pause_markers(self.clock())
            outcome, detail = self.run(folder)
        if outcome == "later" and detail == AWAY:
            if self.mend():
                outcome, detail = self.run(folder)
        if outcome == "later" and detail == AWAY:
            since = self.data.setdefault("away_since", began)
            if began - since >= 900:
                self.alert("share", "the media share has been away for %d minutes\nImports are waiting: %s" % ((began - since) // 60, folder))
        elif outcome != "later":
            self.data.pop("away_since", None)
        retry_alert = False
        with self.lock:
            self.data.pop("working", None)
            current = self.data["queue"].get(folder)
            again = current is not None and current["due"] > began   # another import arrived meanwhile
            if outcome == "later":
                if not again:
                    wait = SETTLE if detail == NEW else RETRY   # a video that is still being copied is ready soon
                    self.data["queue"][folder] = {"due": self.clock() + wait, "tries": entry.get("tries", 0) + (0 if detail == "busy" else 1)}
                self.data["waiting"] = detail
                retry_alert = detail not in ("busy", NEW, AWAY) and self.data["queue"][folder].get("tries", 0) >= TRIES
                if detail != "busy": self.note("retry scheduled: " + folder + " (" + detail[:140] + ")")
            else:
                if not again:
                    self.data["queue"].pop(folder, None)
                self.data.pop("waiting", None)
                self.data["handled"][folder] = began
                if outcome == "done":
                    self.data.setdefault("alerts", {}).pop("import retry " + folder,None)
                    self.data.setdefault("alert_attempts", {}).pop("import retry " + folder,None)
                self.note(("done" if outcome == "done" else "gave up") + ": " + folder + (" (" + detail + ")" if detail else ""))
            show = str((self.roots() or {}).get("tv") or "")
            if (outcome == "done" and self.later and folder != FULL and show and folder.startswith(show.rstrip("/") + "/")
                    and "markers" not in (self.settings().get("skip") or ())):
                self.data["queue"][MARKERS + folder] = {"due": self.clock(), "tries": 0}
            if outcome == "done" and STILL in detail and folder not in self.data["queue"]:
                self.data["queue"][folder] = {"due": self.clock() + SETTLE, "tries": 0}   # back for the episodes that were still being copied
            self.save()
        if retry_alert:
            self.alert("import retry " + folder, "an import is still waiting; Tag will keep retrying\n%s\n%s" % (folder, detail))
        if outcome != "done" and folder not in self.data["queue"]:
            self.alert("import " + folder, "could not handle an import\n%s\n%s" % (folder, detail or "no reason given"))
        return folder, outcome

    def notify_deferred(self):
        """Deliver a restricted assistant's deferred inbox notice from the trusted listener."""
        if not self.settings().get("notify"):
            return
        for item_id,about,why,at in inbox.pending_notifications(self.state):
            # Upkeep owns download alerts: no per-item mail before it has retried.
            if item_id.startswith("download-") and self.settings().get("upkeep"):
                inbox.notified(self.state,item_id,at)
                continue
            # Only a fixed configured transport; inbox data is message text, never a command.
            key="deferred %s %.6f"%(item_id,at)
            self.alert(key,"something needs you\nThe assistant set aside an inbox item. Open Tag inbox to review the reason.")
            if key in self.data.get("alerts",{}):
                inbox.notified(self.state,item_id,at)

    def offer(self, now):
        """When the inbox holds something new and the person named an assistant, start it. It works beside everything else."""
        if not self.helper:
            return
        ended = self.helper.poll()
        if ended:
            with self.lock:
                self.note("assistant %s; %d item(s) still waiting in the inbox" % (ended, inbox.waiting_count(self.state)))
                self.save()
        if now - self.asked < 60 or not self.helper.ready():
            return
        self.asked = now
        ids = inbox.to_offer(self.state, now)
        if not ids:
            return
        inbox.offered(self.state, ids, now)   # counted even when it cannot be started, so a broken command is not tried every minute
        try:
            self.helper.start(len(ids))
            text = "assistant started for %d inbox item(s)" % len(ids)
        except (OSError, ValueError) as err:
            text = "the assistant could not be started: " + str(err)[:120]
        with self.lock:
            self.note(text)
            self.save()

    def pause_markers(self, now, why="an import"):
        self.later.stop()
        self.data["queue"][self.marking] = {"due": now, "tries": 0}
        self.note("markers paused for %s: %s" % (why, self.marking[len(MARKERS):]))
        self.marking = None

    def marked(self, outcome, detail):
        """A background markers run ended."""
        with self.lock:
            key, self.marking = self.marking, None
            entry = self.data["queue"].get(key) or {}
            if outcome == "later":
                self.data["queue"][key] = {"due": self.clock() + RETRY, "tries": entry.get("tries", 0) + 1}
            else:
                self.data["queue"].pop(key, None)
                self.note(("markers done" if outcome == "done" else "markers gave up") + ": " + key[len(MARKERS):] + (" (" + detail + ")" if detail else ""))
            self.save()

    def handler(self, token):
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                given = self.path.rsplit("/", 1)[-1]
                if not self.path.startswith("/tag/") or not hmac.compare_digest(given.encode(), token.encode()):
                    return self.answer(404, {"error": "not found"})
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                    if not 0 < size <= 1048576:
                        raise ValueError
                    payload = json.loads(self.rfile.read(size))
                except (ValueError, OSError):
                    return self.answer(400, {"error": "bad message"})
                folder = hook_folder(listener.roots(), payload)
                if folder:
                    listener.add(folder)
                self.answer(200, {"ok": True, "queued": bool(folder)})

            def do_GET(self):
                self.answer(404, {"error": "not found"})

            def log_message(self, *args):
                pass

        return Handler


def token(keys_dir, state):
    """The secret part of the webhook address. Made once, kept with the other keys."""
    path = (Path(keys_dir) if keys_dir else Path(state)) / "webhook_token"
    try:
        value = path.read_text().strip()
    except OSError:
        value = ""
    if len(value) < 32:
        value = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(value + "\n")
    return value


def transient(detail):
    text=detail.casefold()
    return any(term in text for term in ("tag will retry later", "no route to host", "network is unreachable",
        "connection refused", "connection reset", "timed out", "timeout", "host is down", "volume",
        "library path", "input/output error", "stale file handle", "resource temporarily unavailable",
        "transport endpoint is not connected", "service unavailable", "bad gateway"))

def run_tag(launcher, settings=lambda: {}, state=None, problem=lambda text: None):
    def full():
        """The regular full run goes on by itself, so imports are still handled while it works."""
        with (Path(state) / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return "done", "skipped: a run was already going"
        out = (Path(state) / "full-run.json").open("w")
        job = subprocess.Popen([str(launcher)], stdout=out, stderr=subprocess.PIPE, text=True)
        def watch():
            _, errors = job.communicate()
            out.close()
            try:
                inbox.rows(state, json.loads((Path(state) / "full-run.json").read_text()).get("titles"))
            except (OSError, ValueError, AttributeError):
                pass
            if job.returncode and "Resource temporarily unavailable" not in (errors or ""):
                lines = (errors or "").strip().splitlines()
                problem("the regular full run ended with an error\n" + (lines[-1][:200] if lines else "no message"))
        threading.Thread(target=watch, daemon=True).start()
        return "done", "started"

    told = {}   # folder: when it was last announced

    def run(folder):
        everything = folder == FULL
        if everything and state is not None:
            return full()
        if not everything and not Path(folder).is_dir():
            return "later", AWAY
        try:
            if not everything and settings().get("tidy"):   # files left behind by the video this import replaced
                tidied = subprocess.run([str(launcher), "tidy", "--target", folder, "--confirm", "--priority"], capture_output=True, text=True, timeout=3600)
                if "Resource temporarily unavailable" in tidied.stderr:
                    return "later", "busy"
            # --priority: an import is handled now, beside a full run if one is going
            # Details and pictures only: a show's markers take long, so they follow in the background (Markers below).
            command = [str(launcher)] if everything else [str(launcher), "fill", "--target", folder, "--priority"]
            done = subprocess.run(command, capture_output=True, text=True, timeout=(72 if everything else 12) * 3600)
        except subprocess.TimeoutExpired:
            return "later", "import timed out; Tag will retry later"
        if "Resource temporarily unavailable" in done.stderr:
            return "later", "busy"
        try:
            report = json.loads(done.stdout)
        except ValueError:
            text = (done.stderr or done.stdout).strip().splitlines()
            text = text[-1][:160] if text else "no answer"
            return ("later", text) if transient(text) else ("failed", text)
        if report.get("stopped"):
            return "later", "busy"
        rows = report.get("titles") or []
        if state is not None:
            inbox.rows(state, rows)   # nobody watched this run: logos to make and new pictures to look at wait in the inbox
        if not everything and any("retry after it settles" in issue for row in rows for issue in row.get("issues", [])):
            return "later", NEW
        made = sum(len(row.get("created") or []) for row in rows)
        issues = [issue for row in rows for issue in row.get("issues", [])]
        if not everything and any(transient(issue) for issue in issues):   # a service was away: this import is not finished
            return "later", next(issue for issue in issues if transient(issue))[:140]
        arriving = sum(row.get("unsettled") or 0 for row in rows)
        # One line per title, not per episode: when several episodes of a show arrive in a row, only the first is announced.
        if not everything and made and not arriving and not issues and settings().get("announce") and time.time() - told.get(folder, 0) > ANNOUNCE_GAP:
            told[folder] = time.time()
            # The title is whole now (details and pictures): the person's own command says so, on a TV or wherever it sends it.
            title = re.sub(r"\s*[\[{(](tmdb|tvdb|imdb)[^\])}]*[\])}]", "", Path(folder).name).strip()
            prefix = "Show updated: " if any(row.get("type") == "tv" for row in rows) else "Added: "
            care.alert(settings()["announce"], prefix + title)
        return "done", "%d files made" % made + ("; %d episode(s) %s" % (arriving, STILL) if arriving else "") + ("; " + issues[0][:100] if issues else "")
    return run


class Markers:
    """One show's markers, worked out in the background so the listener stays free for new imports."""
    def __init__(self, launcher, state):
        self.launcher, self.state, self.job = launcher, Path(state), None

    def start(self, folder):
        self.out, self.err = (self.state / "markers-run.json").open("w"), (self.state / "markers-run.err").open("w")
        self.job = subprocess.Popen([str(self.launcher), "markers", "--target", folder, "--background"], stdout=self.out, stderr=self.err)

    def poll(self):
        if self.job is None or self.job.poll() is None:
            return None
        self.out.close(), self.err.close()
        self.job = None
        errors = (self.state / "markers-run.err").read_text(errors="replace")
        if "Resource temporarily unavailable" in errors:
            return "later", "busy"
        try:
            report = json.loads((self.state / "markers-run.json").read_text())
        except ValueError:
            lines = errors.strip().splitlines()
            detail=lines[-1][:160] if lines else "no answer"
            return ("later" if transient(detail) else "failed"),detail
        if report.get("stopped"):
            return "later", "busy"
        rows = report.get("titles") or []
        issues = [issue for row in rows for issue in row.get("issues", [])]
        if any(transient(issue) for issue in issues):
            return "later", next(issue for issue in issues if transient(issue))[:140]
        return "done", "%d files made" % sum(len(row.get("created") or []) for row in rows) + ("; " + issues[0][:100] if issues else "")

    def stop(self):
        if self.job is not None and self.job.poll() is None:
            self.job.send_signal(2)   # Ctrl-C: files are written whole or not at all, and finished episodes are kept
            try:
                self.job.wait(120)
            except subprocess.TimeoutExpired:
                self.job.kill()
                self.job.wait()
        if self.job is not None:
            self.out.close(), self.err.close()
            self.job = None


def running(state, name="lock"):
    """True while a Tag run holds this lock: "lock" for work on the library, "lock-markers" for marker work."""
    with (Path(state) / name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def status(state):
    try:
        data = json.loads((Path(state) / "listen.json").read_text())
    except (OSError, ValueError):
        data = {}
    with (Path(state) / "lock-listen").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            running = False
        except OSError:
            running = True
    return {"running": running, "port": data.get("port"), "working": data.get("working"), "waiting": data.get("waiting"),
            "health_checks": data.get("health_checks") or {},
            "queue": sorted(data.get("queue") or {}), "recent": (data.get("log") or [])[-8:]}


def serve(state, roots, launcher, imports, keys_dir, port=PORT, settings=lambda: {}, notify=lambda text: None, heal=lambda: [], upkeep=lambda: None):
    helper = inbox.Assistant(Path(launcher).parent, state, lambda: settings().get("assistant"))
    state = Path(state)
    with (state / "lock-listen").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # one listener only
        box = []
        listener = Listener(state, roots, run_tag(launcher, settings, state, lambda text: box[0].alert("full run", text)), imports,
                            settings=settings, notify=notify, heal=heal, later=Markers(launcher, state), upkeep=upkeep, busy=lambda: running(state), taken=lambda: running(state, "lock-markers"), helper=helper)
        box.append(listener)
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), listener.handler(token(keys_dir, state)))
        with listener.lock:
            listener.data["port"] = port
            listener.data.pop("working", None)
            listener.note("listening on port %d" % port)
            listener.save()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            while True:
                if not listener.step():
                    time.sleep(5)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
