"""Tag's optional listener. Sonarr and Radarr tell it (Connect > Webhook) that a file was imported;
it then runs Tag on that one title. It only runs while `./run listen` is running."""
import fcntl
import hmac
import http.server
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import subprocess
import threading
import time

SETTLE = 90        # seconds to wait after an import before working on the folder
RETRY = 300        # wait before trying a folder again (another run is going, the share is away, the file is new)
CATCH_UP = 3600    # ask the managers what was imported, in case a message was lost
TRIES = 12
PORT = 8793
FULL = "(full run)"   # the queue entry for a regular run of everything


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
    def __init__(self, state, roots, run, imports, clock=time.time, settings=lambda: {}):
        self.settings = settings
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
        self.tick = self.clock()

    def save(self):
        temp = self.file.with_suffix(".new")
        temp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        temp.replace(self.file)

    def note(self, text):
        self.data["log"] = (self.data["log"] + [time.strftime("%Y-%m-%d %H:%M:%S ") + text])[-40:]

    def add(self, folder, delay=SETTLE, tries=0, why="import"):
        with self.lock:
            entry = self.data["queue"].get(folder) or {"tries": tries}
            entry["due"] = self.clock() + delay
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
                self.save()
            return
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
        if woke or now - self.caught_up > CATCH_UP:
            self.catch_up()
        hours = self.settings().get("full_run_hours") or 0
        with self.lock:
            last = self.data.setdefault("full_run", now)   # counted from when the listener first saw the setting
        if hours and now - last >= hours * 3600 and FULL not in self.data["queue"]:
            with self.lock:
                self.data["full_run"] = now
            self.add(FULL, delay=0, why="regular run")
        with self.lock:
            ready = sorted((entry["due"], folder) for folder, entry in self.data["queue"].items() if entry["due"] <= now)
            if not ready:
                return None
            folder = ready[0][1]
            entry = self.data["queue"][folder]
            self.data["working"] = folder
            self.save()
        began = self.clock()
        outcome, detail = self.run(folder)   # ("done" | "later" | "failed", text)
        with self.lock:
            self.data.pop("working", None)
            current = self.data["queue"].get(folder)
            again = current is not None and current["due"] > began   # another import arrived meanwhile
            if outcome == "later" and entry.get("tries", 0) < TRIES:
                if not again:
                    self.data["queue"][folder] = {"due": self.clock() + RETRY, "tries": entry.get("tries", 0) + (0 if detail == "busy" else 1)}
                self.data["waiting"] = detail
            else:
                if not again:
                    self.data["queue"].pop(folder, None)
                self.data.pop("waiting", None)
                self.data["handled"][folder] = began
                self.note(("done" if outcome == "done" else "gave up") + ": " + folder + (" (" + detail + ")" if detail else ""))
            self.save()
        return folder, outcome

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


def run_tag(launcher, settings=lambda: {}):
    def run(folder):
        everything = folder == FULL
        if not everything and not Path(folder).is_dir():
            return "later", "the folder is not there (is the media share connected?)"
        try:
            if not everything and settings().get("tidy"):   # files left behind by the video this import replaced
                tidied = subprocess.run([str(launcher), "tidy", "--target", folder, "--confirm", "--priority"], capture_output=True, text=True, timeout=3600)
                if "Resource temporarily unavailable" in tidied.stderr:
                    return "later", "busy"
            # --priority: an import is handled now, beside a full run if one is going
            command = [str(launcher)] if everything else [str(launcher), "complete", "--target", folder, "--priority"]
            done = subprocess.run(command, capture_output=True, text=True, timeout=(72 if everything else 12) * 3600)
        except subprocess.TimeoutExpired:
            return "failed", "took too long"
        if "Resource temporarily unavailable" in done.stderr:
            return "later", "busy"
        try:
            report = json.loads(done.stdout)
        except ValueError:
            text = (done.stderr or done.stdout).strip().splitlines()
            text = text[-1][:160] if text else "no answer"
            return ("later", text) if "volume" in text or "library path" in text else ("failed", text)
        if report.get("stopped"):
            return "later", "busy"
        rows = report.get("titles") or []
        if not everything and any("retry after it settles" in issue for row in rows for issue in row.get("issues", [])):
            return "later", "the video is still new"
        made = sum(len(row.get("created") or []) for row in rows)
        issues = [issue for row in rows for issue in row.get("issues", [])]
        return "done", "%d files made" % made + ("; " + issues[0][:100] if issues else "")
    return run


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
            "queue": sorted(data.get("queue") or {}), "recent": (data.get("log") or [])[-8:]}


def serve(state, roots, launcher, imports, keys_dir, port=PORT, settings=lambda: {}):
    state = Path(state)
    with (state / "lock-listen").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # one listener only
        listener = Listener(state, roots, run_tag(launcher, settings), imports, settings=settings)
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
