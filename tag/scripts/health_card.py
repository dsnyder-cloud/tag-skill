"""A portable, live, read-only health card (no library walk or import preview)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import os
import tempfile

from PIL import Image, ImageDraw, ImageFont

BG = "#111827"
PANEL = "#1F2937"
TEXT = "#F9FAFB"
MUTED = "#CBD5E1"
TEAL = "#2DD4BF"
AMBER = "#FBBF24"
BLUE = "#60A5FA"
RED = "#F87171"
TRACK = "#374151"
WIDTH = 1000


def number(value):
    return value if type(value) is int and value >= 0 else None


def count(value):
    return f"{value:,}" if number(value) is not None else "—"


def safe_read(path):
    try:
        obj = json.loads(path.read_text())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def probe(t, name, configured, connected):
    if not configured:
        return {"state": "Not configured"}
    if not connected:
        return {"state": "Key unavailable"}
    try:
        if name == "sabnzbd":
            q = t.sabnzbd_get("queue", limit=1, timeout=3).get("queue")
            if not isinstance(q, dict):
                raise ValueError()
            metrics = t.mend.sabnzbd_metrics(q)
            waiting = q.get("noofslots")
            try:
                waiting = number(int(waiting))
            except (ValueError, TypeError):
                waiting = None
            return {"state": "Online", "queue": waiting,
                    "warnings": metrics["warning_count"],
                    "free_gib": metrics["incomplete_downloads_free_gib"]}
        q = t.manager_get(name, "/api/v3/queue?pageSize=1000", timeout=3)
        if not isinstance(q, dict) or number(q.get("totalRecords")) is None:
            raise ValueError()
        rows = q.get("records") or []
        result = {"state": "Online", "queue": q["totalRecords"]}
        if len(rows) == q["totalRecords"]:
            result["pending"] = sum(
                str(r.get("trackedDownloadState", "")).lower() in ("importpending", "importblocked")
                for r in rows if isinstance(r, dict))
            result["blocked"] = sum(
                str(r.get("trackedDownloadState", "")).lower() == "importblocked"
                for r in rows if isinstance(r, dict))
        return result
    except Exception:
        # Endpoints, credentials, and even provider exception strings never go in a card.
        return {"state": "Unavailable"}


def gather(t):
    # Uses the same records as progress. GET only, run in parallel; no health/library scan.
    p = t.progress_snapshot()
    config = t.saved()
    settings = config.get("managers") or {}
    connected = t.managers()
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(probe, t, name, bool(settings.get(name)),
                                    bool(t.sabnzbd()) if name == "sabnzbd" else name in connected)
                   for name in ("sonarr", "radarr", "sabnzbd")}
        managers = {name: future.result() for name, future in futures.items()}
    raw = safe_read(t.STATE / "listen.json")
    queue = raw.get("queue")
    queue = queue if isinstance(queue, dict) else None
    metrics = {"queued": len(queue) if queue is not None else None,
               "retrying": sum(bool(q.get("tries")) for q in queue.values() if isinstance(q, dict))
               if queue is not None else None}
    inbox_state = safe_read(t.STATE / "inbox.json").get("items")
    if isinstance(inbox_state, dict):
        deferred = sum(bool(r.get("left")) for r in inbox_state.values() if isinstance(r, dict))
        metrics.update(waiting=len(inbox_state)-deferred, deferred=deferred)
    elif (t.STATE / "inbox.json").exists():
        metrics.update(waiting=None, deferred=None)
    else:
        # An inbox has never been created on this install.
        metrics.update(waiting=0, deferred=0)
    return p, managers, metrics, config.get("auto") or {}


def status_of(record):
    if not record:
        return "No receipt", MUTED
    if record.get("paused"):
        return "Paused", AMBER
    if record.get("running"):
        return "Running", BLUE
    if record.get("stage") == "finished":
        return "Finished", TEAL
    return "Stopped" if record.get("stage") else "Unknown", AMBER


def ratio(done, total):
    if number(done) is None or number(total) is None or total == 0:
        return None
    return min(1, done / total)


def state_color(state):
    return TEAL if state == "Online" else MUTED if state == "Not configured" else AMBER


def headline(p, managers, metrics):
    li = p.get("listener") or {}
    ib = p.get("inbox") or {}
    if any(m["state"] in ("Unavailable", "Key unavailable") for m in managers.values()):
        return "Check connections", AMBER
    if li and not li.get("running") and not li.get("paused_since"):
        return "Listener offline", AMBER
    if (ib.get("for_the_person") or ib.get("waiting") or metrics.get("retrying")
            or any(m.get("blocked", 0) or m.get("warnings", 0) for m in managers.values())):
        return "Attention pending", AMBER
    if (p.get("trailer_health") or {}).get("problem"):
        return "Trailer sign-in blocked", AMBER
    if li.get("paused_since"):
        return "Listener paused", AMBER
    if p.get("issues") or any((p.get(k) or {}).get("issues") for k in ("photos", "thumbs", "markers_behind", "priority")) or any(
            r.get("errors") or r.get("conflicts") or r.get("walk_errors") for r in p.get("metadata", [])):
        return "Scan issues noted", AMBER
    if not li:
        return "Listener not recorded", MUTED
    if any(m.get("pending", 0) for m in managers.values()):
        return "Imports pending", BLUE
    if any((p.get(k) or {}).get("running") for k in ("markers_behind", "priority", "trailers_run", "thumbs", "photos")) or p.get("running"):
        return "Processing", BLUE
    return "Operational", TEAL


class Card:
    def __init__(self):
        self.im = Image.new("RGB", (WIDTH, 1920), BG)
        self.d = ImageDraw.Draw(self.im)
        self.y = 38

    @staticmethod
    def font(size, bold=False):
        face = "Arial Bold.ttf" if bold else "Arial.ttf"
        fallback = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        for name in ("/System/Library/Fonts/Supplemental/" + face, fallback):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass
        return ImageFont.load_default(size=size)

    def text(self, pos, value, size=22, color=TEXT, bold=False, width=None):
        font = self.font(size, bold)
        value = str(value)
        if width is not None and self.d.textlength(value, font=font) > width:
            while value and self.d.textlength(value+"…", font=font) > width:
                value = value[:-1]
            value += "…"
        self.d.text(pos, value, font=font, fill=color, anchor="lt")

    def right(self, x, y, value, size=22, color=TEXT, bold=False):
        self.d.text((x, y), str(value), font=self.font(size, bold), fill=color, anchor="rt")

    def section(self, title):
        self.text((40, self.y), title, 22, MUTED, True)
        self.y += 35

    def panel(self, height):
        y = self.y
        self.d.rounded_rectangle((40, y, WIDTH-40, y+height), radius=19, fill=PANEL)
        self.y += height+16
        return y

    def bar(self, x, y, width, fraction, color):
        self.d.rounded_rectangle((x, y, x+width, y+12), radius=6, fill=TRACK)
        if fraction is not None and fraction > 0:
            self.d.rounded_rectangle((x, y, x+max(2, round(width*fraction)), y+12), radius=6, fill=color)

    def lane(self, label, data, episodes=False):
        state, color = status_of(data)
        record = data or {}
        done, total = record.get("done"), record.get("total")
        fr = ratio(done, total)
        ep = record.get("episodes") or {} if episodes else {}
        has_ep = bool(ep and number(ep.get("need_markers")) is not None)
        y = self.panel(164 if has_ep else 112)
        self.text((62, y+15), label, 27, TEXT, True)
        issues = number(record.get("issues")) or 0
        if issues:
            state += f"  ·  {count(issues)} issues"
            color = AMBER
        self.right(938, y+19, state, 21, color, True)
        title = f"{count(done)} / {count(total)} titles" if total is not None else f"{count(done)} titles processed"
        self.text((62, y+51), title, 22, MUTED)
        made = f"{count(record.get('created'))} files made"
        if record.get("rewritten"):
            made += f"  ·  {count(record['rewritten'])} updated"
        self.right(938, y+51, made, 20, MUTED)
        self.bar(62, y+86, 876, fr, status_of(data)[1])
        if fr is not None:
            self.text((WIDTH//2-43, y+65), f"{fr*100:.1f}%", 17, TEXT, True)
        if has_ep:
            ep_done, ep_total = ep.get("done"), ep.get("need_markers")
            self.text((62, y+111), f"{count(ep_done)} / {count(ep_total)} episodes", 21, MUTED)
            minutes = ep.get("estimate_minutes")
            estimate = f"ETA {minutes//60}h {minutes%60:02d}m" if number(minutes) is not None else "ETA not available"
            self.right(938, y+111, estimate, 21, MUTED)
            self.bar(62, y+140, 876, ratio(ep_done, ep_total), BLUE)

    def finish(self):
        return self.im.crop((0, 0, WIDTH, self.y+12))


def render(p, managers, metrics, auto, now=None):
    c = Card()
    label, color = headline(p, managers, metrics)
    c.text((40, 36), "TAG", 46, TEXT, True)
    c.text((40, 95), "HEALTH REPORT", 22, MUTED, True)
    c.right(958, 40, (now or datetime.now().astimezone()).strftime("%b %d, %Y  •  %I:%M %p %Z"), 21, MUTED)
    dot_x = 958 - c.d.textlength(label, font=c.font(23, True)) - 27
    c.d.ellipse((dot_x, 89, dot_x+14, 103), fill=color)
    c.right(958, 86, label, 23, color, True)
    c.y = 140

    li = p.get("listener") or {}
    ib = p.get("inbox") or {}
    waiting = metrics.get("waiting", ib.get("waiting"))
    deferred = metrics.get("deferred", ib.get("for_the_person"))
    y = c.panel(116)
    vals = [("Queue", metrics.get("queued"), BLUE),
            ("Retrying", metrics.get("retrying"), AMBER),
            ("Inbox", waiting, BLUE),
            ("Deferred", deferred, AMBER)]
    for i, (name, value, hue) in enumerate(vals):
        x = 62+i*224
        c.text((x, y+16), name, 21, MUTED)
        c.text((x, y+47), count(value), 44, hue if value else TEXT, True)

    c.section("MEDIA PROCESSING")
    # The ordinary and marker lanes are independent. Always show the marker run if active.
    if p.get("running") or not p.get("markers_behind"):
        stage = p.get("stage")
        # No untrusted file names in this label; only known stage classes.
        title = {"reading folders": "Reading title folders", "working": "Library processing",
                 "markers": "Intro / credit markers", "finished": "Last library run"}.get(stage, "Library processing")
        c.lane(title, p, episodes=True)
    if p.get("markers_behind"):
        c.lane("Intro / credit markers", p["markers_behind"], episodes=True)
    if p.get("priority"):
        c.lane("Priority import", p["priority"])
    if p.get("trailers_run"):
        c.lane("Trailer downloads", p["trailers_run"])

    c.section("MANAGERS")
    y = c.panel(134)
    for i, (name, key) in enumerate((("Sonarr", "sonarr"), ("Radarr", "radarr"), ("SABnzbd", "sabnzbd"))):
        x = 62 + i*296
        r = managers.get(key) or {"state":"Unavailable"}
        state = r["state"]
        c.text((x, y+14), name, 27, TEXT, True)
        c.text((x, y+51), state, 20, state_color(state), True)
        c.text((x, y+82), f"{count(r.get('queue'))} queued" if state == "Online" else "Queue unknown", 21, MUTED)
        if r.get("pending") is not None:
            c.text((x, y+107), f"{count(r['pending'])} import pending", 18, AMBER if r.get("blocked") else BLUE if r["pending"] else MUTED)
        elif key == "sabnzbd" and r.get("free_gib") is not None:
            warning = r.get("warnings")
            c.text((x, y+107), f"{r['free_gib']/1024:.1f} TiB free · {count(warning)} warnings", 17, AMBER if warning else MUTED)

    c.section("EXTRA MEDIA SCANS")
    y = c.panel(164)
    for i,(title,key) in enumerate((("Photos","photos"),("Thumbnails","thumbs"))):
        record=p.get(key) or {}
        state, hue = status_of(record)
        yy=y+14+i*45
        c.text((62, yy), title, 23, TEXT, True)
        c.text((324, yy), f"{count(record.get('done'))} checked  /  {count(record.get('created'))} made" + (f"  ·  {count(record['issues'])} issues" if record.get("issues") else "") if record else "Not recorded", 19, MUTED)
        c.right(938,yy,state,20,hue,True)
    records=p.get("metadata") or []
    valid=[r for r in records if number(r.get("total")) is not None and number(r.get("existing")) is not None]
    if valid:
        existing=sum(min(r["total"],r["existing"]+(number(r.get("created")) or 0)) for r in valid)
        total=sum(r["total"] for r in valid)
        metadata=f"{count(existing)} / {count(total)}  •  {len(valid)} recorded roots"
        issues=sum(sum(number(r.get(k)) or 0 for k in ("errors","conflicts","walk_errors")) for r in valid)
        mstate="Running" if any(r.get("running") for r in valid) else f"{issues} issues" if issues else "Last receipts"
        mc=AMBER if issues else BLUE if mstate=="Running" else TEAL
    else:
        metadata,mstate,mc="Not recorded","Unknown",MUTED
    c.text((62,y+106),"NFO metadata",23,TEXT,True)
    c.text((324,y+106),metadata,19,MUTED)
    c.right(938,y+106,mstate,20,mc,True)

    c.text((40,c.y+2),"Listener: " + ("Running" if li.get("running") else "Paused" if li.get("paused_since") else "Offline" if li else "Unknown"),21,MUTED,True)
    c.right(958,c.y+2,"Auto repairs: " + ("On" if auto.get("upkeep") else "Off") + "   ·   Alerts: " + ("On" if auto.get("notify") else "Off"),20,MUTED)
    c.y+=43
    return c.finish()


def main(t, argv):
    parser = argparse.ArgumentParser(description=__doc__, prog="tag health-card")
    parser.add_argument("--output", type=Path, required=True, help="Destination PNG (no media changed)")
    args = parser.parse_args(argv)
    path = args.output.expanduser()
    if path.suffix.lower() != ".png":
        parser.error("--output must have a .png extension")
    if not path.parent.is_dir():
        parser.error("--output parent must exist")
    data = gather(t)
    im = render(*data)
    with tempfile.NamedTemporaryFile(suffix=".png", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        im.save(tmp, format="PNG")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    print(json.dumps({"action":"health-card", "output": str(path.absolute()), "status": headline(*data[:3])[0]}))
    return 0
