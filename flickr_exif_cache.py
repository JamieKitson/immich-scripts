#!/usr/bin/env python3
"""Cache the EXIF date taken of every photo in the Flickr backup (read-only on the backup).

Fills flickr-exif.json, the same cache flickr_check.py uses (path -> "YYYY:MM:DD HH:MM:SS", or ""
if the file has no EXIF date). Files already in the cache are skipped, so rerunning (or Ctrl-C and
rerunning) carries on where it left off. The cache is saved every --save-every seconds, atomically,
and on exit, so little is lost if the script is killed.

Prints progress with the current rate and an estimate of the time remaining.

    pip install pillow
    ./flickr_exif_cache.py
    ./flickr_exif_cache.py --since 2008-01 --until 2008-12
"""
import argparse
import json
import os
import sys
import time

from flickr_check import ExifDates, load_flickr, parse_bound
from immich_favourites import FlickrIndex, log


def fmt(secs):
    secs = int(secs)
    h, r = divmod(secs, 3600)
    m, s = divmod(r, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def save(exif):
    tmp = exif.path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(exif.cache, f)
    os.replace(tmp, exif.path)
    exif.dirty = False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flickr-root", default="/mnt/disk/flickrBackup/jamie/")
    ap.add_argument("--flickr-cache", default="flickr-index.json")
    ap.add_argument("--reindex-flickr", action="store_true", help="Re-crawl the Flickr backup")
    ap.add_argument("--exif-cache", default="flickr-exif.json")
    ap.add_argument("--since", help="First month/day, YYYY-MM or YYYY-MM-DD (default: everything)")
    ap.add_argument("--until", help="Last month/day, inclusive (default: everything)")
    ap.add_argument("--save-every", type=float, default=30, help="Seconds between cache saves")
    ap.add_argument("--report-every", type=float, default=10, help="Seconds between progress lines")
    args = ap.parse_args()

    if not os.path.isdir(args.flickr_root) and not os.path.exists(args.flickr_cache):
        sys.exit(f"Flickr root not found: {args.flickr_root}")
    since = parse_bound(args.since, False) if args.since else None
    until = parse_bound(args.until, True) if args.until else None

    index = FlickrIndex(args.flickr_root, args.flickr_cache, args.reindex_flickr, None)
    flickr, ignored = load_flickr(index, since, until)
    exif = ExifDates(args.exif_cache)
    todo = [f for f in flickr if f["path"] not in exif.cache]
    log(f"{len(flickr)} backup files in range ({ignored} other files ignored), "
        f"{len(flickr) - len(todo)} already cached, {len(todo)} to do")
    if not todo:
        return

    t0 = last_save = last_report = time.time()
    done = with_date = 0
    try:
        for f in todo:
            if exif.get(f):
                with_date += 1
            done += 1
            now = time.time()
            if now - last_save >= args.save_every:
                save(exif)
                last_save = now
            if now - last_report >= args.report_every or done == len(todo):
                last_report = now
                el = now - t0
                rate = done / el
                log(f"{done}/{len(todo)} ({done * 100 / len(todo):.1f}%) at {f['minute']:%Y-%m-%d}, "
                    f"{rate:.1f} files/s, {with_date} with a date, elapsed {fmt(el)}, "
                    f"remaining ~{fmt((len(todo) - done) / rate)}")
    except KeyboardInterrupt:
        log("interrupted; run again to continue")
    finally:
        save(exif)
        el = time.time() - t0
        log(f"cached {done} files in {fmt(el)} ({done / max(el, 1e-9):.1f} files/s); "
            f"{len(exif.cache)} entries in {exif.path}")


if __name__ == "__main__":
    main()
