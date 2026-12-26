"""Explicit, resumable quality-only audit of existing movie/TV trailers.

Never changes a title's NFO, never changes a missing trailer, never upscales.
Inspect the current file and linked source first; an official alternate for the
same verified TMDB title is optional. All network checks use Tag's established
trailer transport (including the user's existing, optional browser choice).
"""
import argparse
import collections
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import engine
import tag
import trailers

TARGET_HEIGHT = 1080
BATCH = 12
DOWNLOAD_BATCH = 3
PAUSE = 5
RETRY = 15 * 60
MAX_ATTEMPTS = 3


def file_version(path):
    st = path.stat()
    return [st.st_size, st.st_mtime_ns, st.st_ino]


def resolution(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height,codec_name:format=duration",
                          "-of", "json", str(path)], capture_output=True, text=True, timeout=45, check=True)
    data = json.loads(out.stdout)
    stream = data["streams"][0]
    return (int(stream["width"]), int(stream["height"]), str(stream["codec_name"]),
            float(data["format"]["duration"]))


def better(new, old):
    # Require genuinely more image samples in both dimensions, not a file's label.
    return new[0] >= old[0] and new[1] > old[1] and new[0] * new[1] > old[0] * old[1]


def trailer_files(folder):
    with os.scandir(folder) as entries:
        return sorted(Path(ent.path) for ent in entries if not ent.name.startswith(".")
                      and Path(ent.name).suffix.lower() in trailers.VIDEO
                      and re.search(r"(?i)(?:^|[ ._-])trailer$", Path(ent.name).stem)
                      and ent.is_file(follow_symlinks=False))


def nfo_for(folder, kind):
    paths = [folder / "tvshow.nfo"] if kind == "tv" else [folder / "movie.nfo"] + sorted(folder.glob("*.nfo"))
    for p in dict.fromkeys(paths):
        if not p.is_symlink() and p.is_file() and engine.nfo_is_details(p):
            # Only use unique title metadata, never an episode or trailer-specific NFO.
            if kind == "tv" and p.name != "tvshow.nfo":
                continue
            return p
    return None


def source_resolution(link, browser=None, run=subprocess.run):
    program, node = trailers.tools()
    cmd = [program, "--no-playlist", "--ignore-config", "--no-cache-dir", "--no-warnings",
           "--socket-timeout", "25", "--retries", "1", "--skip-download", "--simulate",
           "-f", trailers.FORMAT, "-S", trailers.FORMAT_SORT, "--format-sort-force",
           "--match-filter", "duration<=900 & !is_live", "--print", "%(width)s,%(height)s,%(duration)s"]
    if node:
        cmd += ["--js-runtimes", "node:" + node]
    if browser in trailers.BROWSERS:
        cmd += ["--cookies-from-browser", browser]
    try:
        result = run(cmd + [link], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        return None, "source metadata timed out"
    if result.returncode:
        lines = (result.stderr or "").strip().splitlines()
        reason = lines[-1] if lines else "source metadata unavailable"
        # Classify only; do not persist remote data or account-specific error messages.
        if trailers.browser_access_problem(reason):
            return None, "browser sign-in access unavailable"
        if any(word in reason.lower() for word in trailers.SIGN_IN):
            return None, "source needs sign-in or is rate-limited"
        return None, "source unavailable"
    try:
        width, height, seconds = result.stdout.strip().splitlines()[-1].split(",")
        if 5 <= float(seconds) <= trailers.LONGEST:
            return (int(width), int(height)), ""
    except (ValueError, IndexError):
        pass
    return None, "source has no verified trailer resolution"


def alternate_links(services, nfo, kind, original, height):
    info = engine.read_nfo(nfo, kind)
    if not info.get("tmdb_id"):
        return []
    data = services.tmdb("/" + kind + "/" + str(info["tmdb_id"]) + "/videos")
    rows = [v for v in (data or {}).get("results", []) if isinstance(v,dict) and v.get("official") and v.get("site")=="YouTube" and v.get("type")=="Trailer" and engine.youtube_id(v.get("key")) and engine.number(v.get("size")) > height]
    # Quality only, with no red-band preference for already-present trailers.
    rows.sort(key=lambda v: -engine.number(v.get("size")))
    return [url for v in rows if (url := "https://www.youtube.com/watch?v=" + v["key"]) != original][:3]


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()


def replace_verified(target, made, old_version, old, inspect=resolution):
    if target.is_symlink() or target.suffix.lower() not in {".mp4", ".m4v"}:
        return False
    newer = inspect(made)
    if not better(newer, old) or newer[2] != "h264" or not 5 <= newer[3] <= trailers.LONGEST:
        return False
    # Stage on the NAS beside its old file, verify full copy and the actual resulting resolution.
    part = target.with_name(".tag-quality-" + os.urandom(8).hex() + ".tmp")
    try:
        shutil.copyfile(made, part)
        if sha(made) != sha(part) or not better(inspect(part), old):
            return False
        if target.is_symlink() or file_version(target) != old_version:
            return False
        os.chmod(part, target.stat().st_mode & 0o777)
        os.replace(part, target)
        return True
    finally:
        try:
            part.unlink()
        except FileNotFoundError:
            pass


def load(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {"rows": {}, "inventory_complete": False, "scan_errors": 0}


def save(path, state):
    state["updated"] = time.time()
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(state))
    temp.replace(path)


def summary(state):
    counts = collections.Counter(v.get("status", "unchecked") for v in state["rows"].values())
    heights = collections.Counter(str(v["old"][1]) for v in state["rows"].values() if v.get("old"))
    return {"inventory_complete": state["inventory_complete"], "scan_errors": state["scan_errors"],
            "total": len(state["rows"]), "status": dict(counts), "original_heights": dict(heights),
            "planned": sum(bool(v.get("plan")) for v in state["rows"].values() if v["status"] in {"candidate","retry"}),
            "paused": state.get("paused"), "updated": state.get("updated")}


def inventory(roots, state, receipt):
    rows = state["rows"]
    errors = 0
    for kind, root in roots.items():
        root = Path(root)
        if not root.is_dir():
            errors += 1
            continue
        try:
            folders = sorted(root.iterdir())
        except OSError:
            errors += 1
            continue
        for i, folder in enumerate(folders):
            if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
                continue
            try:
                files=trailer_files(folder)
                for p in files:
                    row=rows.setdefault(str(p), {"kind": kind, "status": "unchecked"})
                    if len(files)>1:
                        row["multiple"]=True
            except OSError:
                errors += 1
            if i % 20 == 0:
                save(receipt,state)
        save(receipt, state)
    state["scan_errors"] = errors
    state["inventory_complete"] = not errors
    save(receipt, state)


def audit_and_upgrade(state, receipt, browser, services, confirm, batch=BATCH):
    # Probe all actual local files first. Persist each result to resume without rescanning.
    for name, row in state["rows"].items():
        if row["status"] not in {"unchecked", "probe_retry"} or row.get("retry_after", 0)>time.time():
            continue
        p = Path(name)
        try:
            row["version"] = file_version(p)
            row["old"] = list(resolution(p))
            row["status"] = "already_hd" if row["old"][1] >= TARGET_HEIGHT else "candidate"
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
            row["attempts"]=row.get("attempts",0)+1
            row["status"]="probe_retry" if row["attempts"]<MAX_ATTEMPTS else "local_probe_failed"
            row["retry_after"]=time.time()+RETRY
        save(receipt, state)
    if not confirm or state.get("cooldown_until",0)>time.time():
        return
    # Discovery is read-only and independent of the library/transfer locks. Plan at
    # most one small batch per wake, retaining verified candidate links in the receipt.
    done = 0
    state.pop("paused", None)
    for name, row in state["rows"].items():
        if row["status"] not in {"candidate", "retry"} or row.get("retry_after",0)>time.time() or row.get("plan"):
            continue
        if done >= batch:
            break
        p = Path(name)
        if not eligible(p,row):
            save(receipt,state)
            continue
        done += 1
        try:
            nfo = nfo_for(p.parent, row["kind"])
            link = trailers.nfo_link(nfo) if nfo else None
            if not link:
                row["status"]="no_link"
                continue
            candidates=[link]
            checked=set()
            uncertain=False
            while candidates:
                candidate=candidates.pop(0)
                if candidate in checked:
                    continue
                checked.add(candidate)
                size,why=source_resolution(candidate)
                sign=None
                if not size and browser and ("sign-in" in why or "rate-limited" in why):
                    size,why=source_resolution(candidate,browser)
                    sign=browser
                if not size and ("sign-in" in why or "rate-limited" in why):
                    state["paused"]=why
                    row["status"]="retry"
                    row["retry_after"]=time.time()+RETRY
                    state["cooldown_until"]=row["retry_after"]
                    return
                if not size:
                    uncertain=True
                if size and better(size,row["old"]):
                    row["plan"]={"link":candidate,"size":list(size),"signed":bool(sign)}
                    row["status"]="candidate"
                    row.pop("retry_after",None)
                    break
                if candidate==link:
                    try:
                        candidates.extend(alternate_links(services,nfo,row["kind"],link,row["old"][1]))
                    except (engine.TagError,OSError,ValueError):
                        uncertain=True
            else:
                if uncertain:
                    retry_row(row,"source_check_failed")
                else:
                    row["status"]="no_better_source"
        except (OSError,subprocess.SubprocessError,ValueError,KeyError,IndexError):
            retry_row(row,"source_check_failed")
        finally:
            save(receipt,state)
        time.sleep(PAUSE)
    # Publication is deliberately a single writer. A normal trailer batch signals
    # intent before claiming the lane, and can run between quality upgrades.
    done=0
    for name,row in state["rows"].items():
        if done>=DOWNLOAD_BATCH:
            break
        if row["status"] not in {"candidate","retry"} or row.get("retry_after",0)>time.time() or not row.get("plan"):
            continue
        p=Path(name)
        if not eligible(p,row):
            save(receipt,state)
            continue
        if legacy_full_run():
            state["paused"]="Source checks continue; waiting for legacy library run to finish before upgrades"
            save(receipt,state)
            return
        with (tag.STATE/"lock-trailer-normal").open("a") as normal,(tag.STATE/"lock-trailers").open("a") as lane:
            try:
                fcntl.flock(normal,fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(lane,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                state["paused"]="Regular trailer downloads have priority; verified upgrades queued"
                save(receipt,state)
                return
            # Release the intent lock once the transfer lane is ours: normal work
            # can signal intent while this single download finishes.
            fcntl.flock(normal,fcntl.LOCK_UN)
            state.pop("paused",None)
            done+=1
            try:
                plan=row["plan"]
                candidate=trailers.video_link(plan.get("link"))
                if not candidate or not better(plan["size"],row["old"]):
                    row.pop("plan",None)
                    retry_row(row,"upgrade_failed")
                    continue
                sign=browser if plan.get("signed") else None
                with tempfile.TemporaryDirectory(prefix="tag-quality-") as work:
                    made,reason=trailers.download(candidate,work,browser=sign)
                    if not made and browser and not sign and any(word in reason.lower() for word in trailers.SIGN_IN):
                        for item in Path(work).iterdir():
                            if item.is_file():
                                item.unlink()
                        made,reason=trailers.download(candidate,work,browser=browser)
                    if made:
                        upgraded=list(resolution(made))
                        if replace_verified(p,made,row["version"],row["old"]):
                            row.update(status="upgraded",new=upgraded)
                            row.pop("plan",None)
                    if row["status"]!="upgraded":
                        row.pop("plan",None)
                        retry_row(row,"upgrade_failed")
                        if not made and (trailers.browser_access_problem(reason) or any(word in reason.lower() for word in trailers.BLOCKED)):
                            state["paused"]="shared source or browser access failure"
                            state["cooldown_until"]=time.time()+RETRY
                            return
            except (OSError,subprocess.SubprocessError,ValueError,KeyError,IndexError):
                row.pop("plan",None)
                retry_row(row,"upgrade_failed")
            finally:
                save(receipt,state)
        time.sleep(PAUSE)


def retry_row(row, final):
    row["attempts"]=row.get("attempts",0)+1
    row["status"]="retry" if row["attempts"]<MAX_ATTEMPTS else final
    row["retry_after"]=time.time()+RETRY


def eligible(p,row):
    try:
        if p.is_symlink() or p.parent.is_symlink() or not p.is_file() or file_version(p)!=row["version"]:
            row["status"]="changed_or_missing"
            return False
    except OSError:
        retry_row(row,"local_probe_failed")
        return False
    if row.get("multiple"):
        row["status"]="multiple_trailers_review"
        return False
    if p.suffix.lower() not in {".mp4",".m4v"}:
        row["status"]="non_mp4_review"
        return False
    return True


def legacy_full_run():
    # A previously started version of Tag did not signal priority and would
    # silently skip its trailer batch if it could not claim the trailer lane.
    # Only its upgrades wait; even it cannot block read-only source discovery.
    with (tag.STATE/"lock").open("a") as full:
        try:
            fcntl.flock(full,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            try:
                progress=json.loads((tag.STATE/"progress.json").read_text())
                return not progress.get("trailer_priority_v2")
            except (OSError,ValueError):
                return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", action="store_true", help="Replace only verified higher-resolution trailers")
    parser.add_argument("--status", action="store_true", help="Read the receipt only")
    args = parser.parse_args()
    receipt = tag.STATE / "trailer-quality.json"
    if args.status:
        print(json.dumps(summary(load(receipt))))
        return
    with (tag.STATE / "lock-trailer-quality").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state=load(receipt)
        config=tag.saved()
        if not state["inventory_complete"]:
            inventory(config.get("roots") or {}, state, receipt)
        if not state["inventory_complete"]:
            return
        browser = (config.get("auto") or {}).get("trailer_sign_in")
        audit_and_upgrade(state,receipt,browser,tag.services(),args.confirm)
        print(json.dumps(summary(state)))


if __name__ == "__main__":
    main()
