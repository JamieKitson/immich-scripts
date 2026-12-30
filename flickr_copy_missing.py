#!/usr/bin/env python3
"""Copy the photos and videos that flickr_check.py found to be missing into the main library.

  * Photos (flickr-missing.txt) are copied from the Flickr backup to <dest>/YYYY/
  * Videos (flickr-missing-videos.txt) are extracted from the Flickr export zips to <dest>/videos/,
    because the backup only holds a still image of most of them

Files are renamed to YYYY-MM-DD-HH-MM-<title>-<flickr id>.<ext>, as flickr_recover.py does, using the
date in the backup's folder and file name. Extracted videos get that date as their modified time,
which Immich falls back to when a video has no date of its own.

Nothing is ever overwritten, and nothing is changed in the backup or the zips. Each file is written
as <name>.part and renamed when complete, so stopping the script never leaves a half-copied file
under its real name; run it again to continue. Dry run unless --apply is given. Run it on the server,
where the paths in the lists exist. Standard library only.

Every result is written to flickr-copy-missing.csv (or -dryrun.csv) as it happens:

  copied / would_copy  done, or what --apply would do
  exists               already in the destination with the same size
  conflict             the destination has a file of that name but another size; left alone
  known_present        skipped, see KNOWN_PRESENT
  not_found            the source is not in the backup, or the video is not in the zips
  error                see the reason column

    python3 flickr_copy_missing.py            # dry run
    python3 flickr_copy_missing.py --apply
"""
import argparse
import csv
import glob
import os
import re
import shutil
import sys
import zipfile
from collections import Counter
from datetime import datetime

NAME_RE = re.compile(r"^(\d\d)-(\d\d)-(\d\d)-(.+)-(\d+)\.([A-Za-z0-9]+)$")
MONTH_RE = re.compile(r"^(\d{4})-(\d\d)$")
ZIP_VIDEO_RE = re.compile(r"_(\d+)\.(mov|mp4|avi|m4v|3gp|mpg|mpeg|wmv|mts|mkv|webm|ogg|ogv)$", re.I)

# In flickr-missing.txt, but Immich has them with a time exactly one hour out (DSC09330-DSC09334, 2003-03-30)
KNOWN_PRESENT = {"8125146364", "8125127129", "8125127383", "8125146926", "8125147130"}


def parse_path(path):
    """Flickr backup path -> (date, title, flickr id, ext); ValueError if it isn't one."""
    folder, name = path.replace("\\", "/").split("/")[-2:]
    m, fm = NAME_RE.match(name), MONTH_RE.match(folder)
    if not (m and fm):
        raise ValueError("not a Flickr backup path")
    return datetime(int(fm[1]), int(fm[2]), int(m[1]), int(m[2]), int(m[3])), m[4], m[5], m[6]


def index_zips(zip_dir, wanted):
    """{flickr id: (zip path, ZipInfo)} for the wanted videos."""
    found = {}
    for path in sorted(glob.glob(os.path.join(zip_dir, "*.zip"))):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                m = ZIP_VIDEO_RE.search(info.filename)
                if m and m[1] in wanted:
                    found[m[1]] = (path, info)
    return found


def write_file(src, dest, size):
    """Copy an open file to dest through dest.part, checking the size and never replacing dest."""
    part = dest + ".part"
    with open(part, "wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
        out.flush()
        os.fsync(out.fileno())
    if os.path.getsize(part) != size:
        raise OSError(f"copied {os.path.getsize(part)} bytes, expected {size}")
    return part


def finish(part, dest):
    if os.path.exists(dest):
        raise OSError("destination appeared while copying")
    os.rename(part, dest)


def copy_photo(path, dest, size):
    with open(path, "rb") as src:
        part = write_file(src, dest, size)
    shutil.copystat(path, part)
    finish(part, dest)


def extract_video(zip_path, info, dest, when):
    with zipfile.ZipFile(zip_path) as z, z.open(info) as src:  # reading to the end checks the CRC
        part = write_file(src, dest, info.file_size)
    os.utime(part, (when.timestamp(), when.timestamp()))
    finish(part, dest)


def read_lines(path):
    with open(path, encoding="utf-8") as f:
        return [line.rstrip("\r\n") for line in f if line.strip()]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", default="/mnt/sea5t/backup/MissingFromFlickrBackup")
    ap.add_argument("--zip-dir", default="/mnt/sea5t/flickr", help="Folder of the Flickr export zips")
    ap.add_argument("--missing-list", default="flickr-missing.txt")
    ap.add_argument("--missing-videos", default="flickr-missing-videos.txt")
    ap.add_argument("--no-photos", action="store_true", help="Only do the videos")
    ap.add_argument("--no-videos", action="store_true", help="Only do the photos")
    ap.add_argument("--report", help="CSV log (default: flickr-copy-missing.csv, or -dryrun.csv)")
    ap.add_argument("--apply", action="store_true", help="Actually copy (default is a dry run)")
    args = ap.parse_args()

    photos = [] if args.no_photos else read_lines(args.missing_list)
    # columns: kind, status, flickr id, link, backup path
    videos = [] if args.no_videos else [line.split("\t")[4] for line in read_lines(args.missing_videos)]

    # Stop if a source isn't there at all (wrong machine, drive not mounted) instead of
    # reporting every file as not found.
    if photos:
        root = os.path.dirname(os.path.dirname(photos[0]))
        if not os.path.isdir(root):
            sys.exit(f"Flickr backup not found: {root}")
    zipped = {}
    if videos:
        if not glob.glob(os.path.join(args.zip_dir, "*.zip")):
            sys.exit(f"no zips in {args.zip_dir}")
        print("reading the zip indexes...", flush=True)
        zipped = index_zips(args.zip_dir, {parse_path(p)[2] for p in videos})

    # Plan every file first, so the space needed is known before anything is copied.
    plan, total = [], 0
    for kind, path in [("photo", p) for p in photos] + [("video", p) for p in videos]:
        status, reason, dest, size, source = "would_copy", "", "", 0, path
        try:
            when, title, fid, ext = parse_path(path)
            if kind == "photo":
                folder = f"{when:%Y}"
                if fid in KNOWN_PRESENT:
                    status = "known_present"
                elif not os.path.isfile(path):
                    status, reason = "not_found", "not in the Flickr backup"
                else:
                    size = os.path.getsize(path)
            else:
                folder = "videos"
                if fid not in zipped:
                    status, reason = "not_found", "not in the zips"
                else:
                    zip_path, info = zipped[fid]
                    source, size = f"{zip_path}:{info.filename}", info.file_size
                    ext = info.filename.rsplit(".", 1)[-1].lower()
            if status == "would_copy":
                dest = os.path.join(args.dest, folder, f"{when:%Y-%m-%d-%H-%M}-{title}-{fid}.{ext}")
                if os.path.exists(dest):
                    same = os.path.getsize(dest) == size
                    status, reason = ("exists", "") if same else ("conflict", "destination has another size")
                else:
                    total += size
        except (ValueError, OSError) as e:
            status, reason = "error", str(e)
        plan.append((kind, path, source, dest, size, status, reason))

    todo = sum(1 for p in plan if p[5] == "would_copy")
    print(f"{todo} files to copy, {total / 1e9:.2f} GB", flush=True)
    if args.apply and todo:
        os.makedirs(args.dest, exist_ok=True)
        free = shutil.disk_usage(args.dest).free
        if free < total * 1.05:
            sys.exit(f"not enough space in {args.dest}: {free / 1e9:.2f} GB free")

    report = args.report or ("flickr-copy-missing.csv" if args.apply else "flickr-copy-missing-dryrun.csv")
    append = args.apply and os.path.exists(report) and os.path.getsize(report) > 0
    stats, n = Counter(), 0
    with open(report, "a" if append else "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if not append:
            w.writerow(["kind", "status", "reason", "bytes", "source", "destination"])
        try:
            for kind, path, source, dest, size, status, reason in plan:
                if status == "would_copy" and args.apply:
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        if kind == "photo":
                            copy_photo(path, dest, size)
                        else:
                            when, _, fid, _ = parse_path(path)
                            extract_video(*zipped[fid], dest, when)
                        status = "copied"
                    except (OSError, zipfile.BadZipFile) as e:
                        status, reason = "error", str(e)
                    n += 1
                    if n % 100 == 0 or n == todo:
                        print(f"  {n}/{todo} done", flush=True)
                stats[kind, status] += 1
                w.writerow([kind, status, reason, size, source, dest])
                fh.flush()
                if status in ("conflict", "not_found", "error"):
                    print(f"{status}: {source} {reason}")
        except KeyboardInterrupt:
            print("interrupted; run again to continue from there")

    print()
    for (kind, status), count in sorted(stats.items()):
        print(f"{count:6d}  {kind:5}  {status}")
    print(f"\nFull log: {report}" + ("" if args.apply else "   (dry run; use --apply to copy)"))


if __name__ == "__main__":
    main()
