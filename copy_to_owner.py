#!/usr/bin/env python3
"""Copy the files our scripts added to the library onto another copy of it, such as the drives from the
machine that owns the Resilio folders.

Only these files are copied, taken from the scripts' own logs:

  * photos and videos added by flickr_copy_missing.py    (flickr-copy-missing.csv)
  * sidecars written by flickr_gps_sidecars.py           (flickr-gps-sidecars-apply.jsonl)

Nothing is ever overwritten or deleted on either drive. A sidecar is copied only if its photo is on the
other drive too, with the same size. Each file is written as <name>.part, read back and compared with
the original, and only then given its real name. Modified times are kept. Dry run unless --apply.

Say where each library folder is on the other drive with --map (repeatable). Files outside the mapped
folders are counted and left out, so the drives can be done one at a time. The script stops if a target
is on the same drive as its source, or doesn't look like the same library: usually that means the drive
isn't mounted.

    ./copy_to_owner.py --map /mnt/sea5t/backup=/mnt/owner/backup
    ./copy_to_owner.py --map /mnt/sea5t/backup=/mnt/owner/backup --apply

Results are appended to copy-to-owner-dryrun.jsonl or copy-to-owner-apply.jsonl as they happen. It is
safe to stop and run again: files already there are recognised. Standard library only.

  copied / would_copy             done, or what --apply would do
  exists                          the same file is already there
  conflict                        a different file of that name is there; left alone
  photo_missing, photo_differs    the sidecar's photo isn't there, or has another size; not copied
  source_missing                  no longer in the library here (for example an undone sidecar)
  error                           see the reason
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
from collections import Counter


def load_files(media_log, sidecar_log):
    """[(kind, path)] of everything the scripts added, photos and videos first."""
    media, sidecars = {}, {}
    if os.path.exists(media_log):
        with open(media_log, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["status"] in ("copied", "exists") and r["destination"]:
                    media[r["destination"]] = True
    if os.path.exists(sidecar_log):
        with open(sidecar_log, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue  # half-written last line
                if r["status"] in ("written", "already_written"):
                    sidecars[r["sidecar"]] = True
    return [("media", p) for p in media] + [("sidecar", p) for p in sorted(sidecars)]


def target_path(path, maps):
    for src, dst in maps:
        if path.startswith(src + "/"):
            return os.path.join(dst, *path[len(src) + 1:].split("/"))
    return None


def check_map(src, dst, same_drive):
    for p in (src, dst):
        if not os.path.isdir(p):
            sys.exit(f"Folder not found: {p}")
    if not same_drive and os.stat(src).st_dev == os.stat(dst).st_dev:
        sys.exit(f"{dst} is on the same drive as {src}: is the other drive mounted?")
    folders = [e.name for e in os.scandir(src) if e.is_dir() and not e.name.startswith((".", "lost+found"))]
    there = [n for n in folders if os.path.isdir(os.path.join(dst, n))]
    if len(there) * 2 < len(folders):
        sys.exit(f"{dst} doesn't look like a copy of {src}: it has {len(there)} of its {len(folders)} folders")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.digest()


def same_file(a, b, exact):
    """Same size and time (within 2 s, as some file systems round), otherwise compare the contents."""
    sa, sb = os.stat(a), os.stat(b)
    if sa.st_size != sb.st_size:
        return False
    return (not exact and abs(sa.st_mtime - sb.st_mtime) <= 2) or sha256(a) == sha256(b)


def copy(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    part, h = dst + ".part", hashlib.sha256()
    with open(src, "rb") as i, open(part, "wb") as o:
        while chunk := i.read(1 << 20):
            h.update(chunk)
            o.write(chunk)
        o.flush()
        os.fsync(o.fileno())
    if sha256(part) != h.digest():
        raise OSError("the copy does not match the original")
    st = os.stat(src)
    os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))
    if os.path.lexists(dst):
        raise OSError("the target appeared while copying")
    os.rename(part, dst)


def plan(kind, src, dst, exact):
    """-> (status, bytes). Media still to be copied counts as there for its own sidecar."""
    if not os.path.isfile(src):
        return "source_missing", 0
    size = os.path.getsize(src)
    if os.path.lexists(dst):
        # Sidecars are tiny, so always compare what is in them
        same = os.path.isfile(dst) and same_file(src, dst, exact or kind == "sidecar")
        return ("exists" if same else "conflict"), size
    if kind == "sidecar":
        photo, other = src[:-len(".xmp")], dst[:-len(".xmp")]
        if not os.path.isfile(other):
            return "photo_missing", size
        if not os.path.isfile(photo) or os.path.getsize(photo) != os.path.getsize(other):
            return "photo_differs", size
    return "would_copy", size


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", action="append", required=True, metavar="LIBRARY=TARGET",
                    help="library folder here, and the same folder on the other drive; repeatable")
    ap.add_argument("--media-log", default="flickr-copy-missing.csv")
    ap.add_argument("--sidecar-log", default="flickr-gps-sidecars-apply.jsonl")
    ap.add_argument("--exact", action="store_true",
                    help="Compare the contents of files already there, not just size and time (slow)")
    ap.add_argument("--same-drive", action="store_true", help="Allow a target on the same drive")
    ap.add_argument("--apply", action="store_true", help="Actually copy (default is a dry run)")
    args = ap.parse_args()

    maps = []
    for m in args.map:
        src, sep, dst = m.partition("=")
        if not (src and sep and dst):
            sys.exit(f"bad --map {m!r}: use LIBRARY=TARGET")
        maps.append((src.rstrip("/"), dst))
        check_map(maps[-1][0], dst, args.same_drive)
    maps.sort(key=lambda m: -len(m[0]))  # the most specific folder wins

    files = load_files(args.media_log, args.sidecar_log)
    if not files:
        sys.exit(f"nothing listed in {args.media_log} or {args.sidecar_log}: run this from their folder")
    todo = [(k, p, target_path(p, maps)) for k, p in files]
    outside = sum(1 for t in todo if not t[2])
    todo = [t for t in todo if t[2]]
    print(f"{len(files)} files in the logs, {outside} outside the mapped folders, {len(todo)} to check", flush=True)

    # Check everything first, so the space needed is known before anything is copied
    stats, need, planned = Counter(), Counter(), []
    log = f"copy-to-owner-{'apply' if args.apply else 'dryrun'}.jsonl"
    with open(log, "a" if args.apply else "w", encoding="utf-8") as out:
        def record(kind, src, dst, status, size, reason=""):
            out.write(json.dumps({"kind": kind, "status": status, "bytes": size, "source": src,
                                  "target": dst, "reason": reason}, ensure_ascii=False) + "\n")
            out.flush()
            stats[kind, status] += 1
            if status in ("conflict", "error"):
                print(f"{status}: {dst} {reason}", flush=True)

        try:
            for n, (kind, src, dst) in enumerate(todo, 1):
                try:
                    status, size = plan(kind, src, dst, args.exact)
                except OSError as e:
                    record(kind, src, dst, "error", 0, str(e))
                    continue
                if status == "would_copy":
                    need[next(d for s, d in maps if src.startswith(s + "/"))] += size
                if status == "would_copy" and args.apply:
                    planned.append((kind, src, dst, size))
                else:
                    record(kind, src, dst, status, size)
                if n % 5000 == 0:
                    print(f"  checked {n}/{len(todo)}", flush=True)
            by_drive = Counter()
            for dst, size in need.items():
                by_drive[os.stat(dst).st_dev] += size
            for dst, size in need.items():
                free = shutil.disk_usage(dst).free
                print(f"{size / 1e9:.2f} GB to copy to {dst}, {free / 1e9:.2f} GB free", flush=True)
                if free < by_drive[os.stat(dst).st_dev] * 1.05 + 200e6:  # small files take a whole block each
                    sys.exit(f"not enough space on {dst}")
            for n, (kind, src, dst, size) in enumerate(planned, 1):
                try:
                    copy(src, dst)
                    record(kind, src, dst, "copied", size)
                except OSError as e:
                    record(kind, src, dst, "error", size, str(e))
                if n % 500 == 0 or n == len(planned):
                    os.fsync(out.fileno())
                    print(f"  copied {n}/{len(planned)}", flush=True)
        except KeyboardInterrupt:
            print("interrupted; run again to continue from there")

    print()
    for (kind, status), n in sorted(stats.items()):
        print(f"{n:7d}  {kind:7}  {status}")
    print(f"\nFull log: {log}" + ("" if args.apply else "   (dry run; use --apply to copy)"))


if __name__ == "__main__":
    main()
