"""Local photo catalog and SMB-readable hidden thumbnail sidecars."""
import concurrent.futures
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace

from PIL import Image, ImageOps
from media_paths import skip_extra_media

EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".tif", ".tiff",
              ".webp", ".bmp", ".dng", ".avif"}
MAX_EDGE = 960
FULL_CHECK = 86400  # seconds between checks of every photo's size and date; new photos are found on every scan


def thumbnail(path, scratch, edge=MAX_EDGE):
    def encode(source):
        with Image.open(source) as opened:
            if opened.format in {"JPEG", "MPO"}:
                opened.draft("RGB", (edge, edge))
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                layer = image.convert("RGBA")
                image = Image.alpha_composite(Image.new("RGBA", layer.size, "black"), layer)
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
            return out.getvalue()

    try:
        return encode(path)
    except (OSError, ValueError):
        if path.suffix.lower() not in {".heic", ".heif", ".dng", ".avif"} or not Path("/usr/bin/sips").is_file():
            raise
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            converted = Path(tmp) / "thumbnail.jpg"
            run = subprocess.run(["/usr/bin/sips", "-Z", str(edge), "-s", "format", "jpeg",
                                  str(path), "--out", str(converted)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
            if run.returncode or not converted.is_file():
                raise ValueError("System photo decoder could not read the image")
            return encode(converted)


def configured(state):
    file = state / "photo-folders.json"
    return json.loads(file.read_text()) if file.exists() else []


def save_folders(state, roots):
    file = state / "photo-folders.json"
    tmp = file.with_suffix(".new")
    tmp.write_text(json.dumps([str(root) for root in roots], ensure_ascii=False, indent=2) + "\n")
    tmp.replace(file)


def scan(roots, state, scratch, publish, sidecar_name, progress, workers):
    """Update the private catalog; each successful thumbnail is separately published no-clobber."""
    db_file = state / "photos.sqlite3"
    counters = dict(indexed=0, created=0, existing=0, deferred=0, issues=0)
    errors = []
    snapshot = time.time_ns()
    now = time.time()

    def error(path, detail):
        counters["issues"] += 1
        if len(errors) < 30:
            errors.append([str(path), detail])

    def make(job):
        root, path, source = job
        try:
            data = thumbnail(path, scratch)
            current = path.lstat()
            if (current.st_size, current.st_mtime_ns, current.st_ino) != (source.st_size, source.st_mtime_ns, source.st_ino):
                return "deferred", None
            return ("created" if publish(root, path, data) else "existing"), None
        except (OSError, ValueError, Image.DecompressionBombError, subprocess.TimeoutExpired) as exc:
            return "failed", type(exc).__name__

    with contextlib.closing(sqlite3.connect(db_file)) as db, concurrent.futures.ThreadPoolExecutor(workers) as pool:
        db.execute("""CREATE TABLE IF NOT EXISTS photos (
            root TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            thumbnail TEXT, status TEXT NOT NULL, seen INTEGER NOT NULL, PRIMARY KEY(root,path))""")
        db.execute("CREATE TABLE IF NOT EXISTS full_checks (root TEXT PRIMARY KEY, at REAL NOT NULL)")
        for root in roots:
            # A photo that is ready and still has its thumbnail beside it needs no question per file, which is a slow
            # round trip on a network share. Once a day every file is looked at, for photos edited under the same name.
            last = db.execute("SELECT at FROM full_checks WHERE root=?", (str(root),)).fetchone()
            full = not last or not 0 <= now - last[0] < FULL_CHECK
            ready = {} if full else {path: SimpleNamespace(st_size=size, st_mtime_ns=mtime) for path, size, mtime in db.execute(
                "SELECT path,size,mtime_ns FROM photos WHERE root=? AND status='ready'", (str(root),))}
            stack = [root]
            readable = True
            while stack:
                folder = stack.pop()
                try:
                    with os.scandir(folder) as stream:
                        entries = {entry.name: entry for entry in stream}
                except OSError as exc:
                    readable = False
                    error(folder, type(exc).__name__)
                    continue
                jobs = []
                rows = []
                for name, entry in entries.items():
                    if skip_extra_media(name):
                        continue
                    path = Path(entry.path)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(path)
                            continue
                        if path.suffix.lower() not in EXTENSIONS or not entry.is_file(follow_symlinks=False):
                            continue
                        other = entries.get(sidecar_name(name))
                        known = ready.get(str(path.relative_to(root))) if other else None
                        if known and other.is_file(follow_symlinks=False):
                            rows.append((path, known, "existing", None))
                            continue
                        source = entry.stat(follow_symlinks=False)
                        if other and other.is_file(follow_symlinks=False) and other.stat(follow_symlinks=False).st_size:
                            rows.append((path, source, "existing", None))
                        elif other:
                            rows.append((path, source, "failed", "Thumbnail path exists but is not a usable file"))
                        elif now - source.st_mtime < 120:
                            rows.append((path, source, "deferred", None))
                        else:
                            jobs.append((root, path, source))
                    except OSError as exc:
                        readable = False
                        error(path, type(exc).__name__)

                def record(path, source, status, detail):
                    if detail:
                        error(path, detail)
                    else:
                        counters[status] += 1
                    counters["indexed"] += 1
                    adjacent = path.with_name(sidecar_name(path.name)).relative_to(root)
                    db.execute("""INSERT OR REPLACE INTO photos VALUES(?,?,?,?,?,?,?)""",
                               (str(root), str(path.relative_to(root)), source.st_size, source.st_mtime_ns,
                                str(adjacent) if status in {"created", "existing"} else None,
                                "ready" if status in {"created", "existing"} else status, snapshot))
                    progress.write(stage="indexing photos", done=counters["indexed"], created=counters["created"],
                                   unchanged=counters["existing"], issues=counters["issues"])
                    if counters["indexed"] % 128 == 0:
                        db.commit()

                for row in rows:
                    record(*row)
                # Executor.map eagerly submits its input. Use a small window even when a folder has 30,000 files.
                for offset in range(0, len(jobs), 32):
                    batch = jobs[offset:offset + 32]
                    for (_, path, source), result in zip(batch, pool.map(make, batch)):
                        record(path, source, *result)
            if readable:
                db.execute("DELETE FROM photos WHERE root=? AND seen<>?", (str(root), snapshot))
                if full:
                    db.execute("INSERT OR REPLACE INTO full_checks VALUES(?,?)", (str(root), now))
            db.commit()
    progress.write(force=True, stage="finished", total=counters["indexed"], done=counters["indexed"],
                   issues=counters["issues"], current=None)
    return {"action": "photos", "catalog": str(db_file), "summary": counters, "failed": errors}
