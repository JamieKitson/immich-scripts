#!/usr/bin/env python3
"""Give library photos the location they had on Flickr, as XMP sidecar files (photo.jpg.xmp).

Photos are only ever opened for reading. The only thing this script creates in the library is new
.xmp files, and it never replaces or edits one that is already there. Dry run unless --apply.

Each sidecar also repeats the photo's own date taken. Without it, Immich takes a date that has no time
zone as UTC and converts it to the zone of the new location, which moves the time it shows.

Coordinates come from the JSON in the Flickr export zips. Photos are linked by date taken, using
flickr-check.csv and immich-index.json (see flickr_check.py). A library photo is used only if

  * its name matches the Flickr title too, or every library photo taken that second has one name
  * all the Flickr photos it matches agree on the location (within --max-spread metres)
  * Flickr's accuracy is at least --min-accuracy (16 is street level, 11 about a city, 1 the world)
  * the file on disk is a JPEG whose own EXIF has the same date taken, and has no location already
  * it has no sidecar yet, under either name (photo.jpg.xmp or photo.xmp)

Results are appended to flickr-gps-sidecars-dryrun.jsonl or flickr-gps-sidecars-apply.jsonl as they
happen, and a rerun skips the photos already there (--restart checks them again). Statuses:

  written / would_write   done, or what --apply would do
  already_written         this exact sidecar is already there
  has_gps, has_sidecar    left alone
  date_mismatch, missing_file, not_jpeg, error    left alone, worth a look

--undo removes the sidecars listed as written in the apply log, but only those that are still exactly
as this script wrote them. It is a dry run too, unless --apply is given.

Run it on the server, where the library paths exist.

    ./flickr_gps_sidecars.py                                  # dry run
    ./flickr_gps_sidecars.py --only /btsync/some/folder --limit 10 --apply
    ./flickr_gps_sidecars.py --apply
"""
import argparse
import csv
import glob
import hashlib
import json
import os
import re
import sys
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from math import cos, hypot, radians

from PIL import Image

from flickr_check import norm, parse_exif, title_key, to_dt
from immich_favourites import DEFAULT_MAPS

STATE = "flickr-gps-sidecars-{}.jsonl"
SIDECAR = """<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:exif="http://ns.adobe.com/exif/1.0/">
   <exif:GPSLatitude>{lat}</exif:GPSLatitude>
   <exif:GPSLongitude>{lon}</exif:GPSLongitude>
   <exif:DateTimeOriginal>{date}</exif:DateTimeOriginal>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


# ---------------------------------------------------------------- coordinates
def xmp_coord(deg, pos, neg):
    """51.465624 -> '51,27.937440N' (the form the XMP specification requires)."""
    micro = round(abs(deg) * 1_000_000)  # whole millionths, so minutes can never round up to 60
    whole, rest = divmod(micro, 1_000_000)
    return f"{whole},{rest * 60 / 1_000_000:.6f}{neg if deg < 0 else pos}"


def xmp_date(taken, subsec, offset):
    """The photo's own date as 2007-05-16T10:52:59.40, with a UTC offset only if the photo has one."""
    subsec, offset = (str(x or "").strip("\x00 ") for x in (subsec, offset))
    return (f"{taken:%Y-%m-%dT%H:%M:%S}" + (f".{subsec}" if re.fullmatch(r"[0-9]+", subsec) else "")
            + (offset if re.fullmatch(r"[+-][0-9]{2}:[0-9]{2}", offset) else ""))


def sidecar_bytes(lat, lon, date):
    return SIDECAR.format(lat=xmp_coord(lat, "N", "S"), lon=xmp_coord(lon, "E", "W"), date=date).encode("utf-8")


def metres(a, b):
    dlon = (a[1] - b[1] + 180) % 360 - 180
    return 111320 * hypot(a[0] - b[0], dlon * cos(radians(a[0])))


def load_geo(zip_dir, cache):
    """{flickr id: [lat, lon, accuracy]} from the export's photo_<id>.json files."""
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    zips = sorted(glob.glob(os.path.join(zip_dir, "*.zip")))
    if not zips:
        sys.exit(f"no zips in {zip_dir}")
    geo = {}
    for path in zips:
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                m = re.search(r"(?:^|/)photo_(\d+)\.json$", name)
                g = m and json.loads(z.read(name)).get("geo")
                if not g:
                    continue
                # Millionths of a degree, as strings: [{"latitude": "51465624", "longitude": "53150", ...}]
                lat, lon = int(g[0]["latitude"]) / 1e6, int(g[0]["longitude"]) / 1e6
                if abs(lat) <= 90 and abs(lon) <= 180 and (lat, lon) != (0, 0):
                    geo[m[1]] = [lat, lon, int(g[0]["accuracy"])]
    with open(cache + ".tmp", "w", encoding="utf-8") as f:
        json.dump(geo, f)
    os.replace(cache + ".tmp", cache)
    return geo


# ---------------------------------------------------------------- matching
def find_targets(rows, assets, geo, args):
    """[{path, lat, lon, date, flickr_ids, match}] for each library photo to locate, and skip counts."""
    local, utc = defaultdict(list), defaultdict(list)
    for a in assets:
        l, u = to_dt(a["local"]), to_dt(a["utc"])
        if l:
            local[l].append(a)
        if u and u != l:
            utc[u].append(a)
    skipped, found = Counter(), {}
    for r in rows:
        if r["status"] != "found" or r["flickr_id"] not in geo:
            continue
        taken, key = parse_exif(r["exif_date"]), title_key({"title": r["title"]})
        match = "time+name"
        hits = [a for a in local[taken] + utc[taken] if norm(a["name"]) == key]
        if not hits:
            # The title was changed on Flickr: trust the time only if it points to one photo
            match, hits = "time", local[taken]
            if len({norm(a["name"]) for a in hits}) != 1:
                skipped["several photos that second" if hits else "only the UTC time matches"] += 1
                continue
        for a in hits:
            found.setdefault(a["id"], (a, []))[1].append((r, match))
    targets = []
    for a, matches in found.values():
        # A match by name beats one by time alone
        named = [m for m in matches if m[1] == "time+name"]
        use = named or matches
        ids = [r["flickr_id"] for r, _ in use]
        best = max(ids, key=lambda i: geo[i][2])
        if any(metres(geo[best], geo[i]) > args.max_spread for i in ids):
            skipped["Flickr photos disagree"] += 1
        elif geo[best][2] < args.min_accuracy:
            skipped["location too rough"] += 1
        else:
            targets.append({"path": a["path"], "lat": geo[best][0], "lon": geo[best][1],
                            "accuracy": geo[best][2], "date": use[0][0]["exif_date"],
                            "flickr_ids": ids, "match": use[0][1]})
    return sorted(targets, key=lambda t: t["path"]), skipped


def host_path(path, maps):
    for host, container in maps:
        if path.startswith(container.rstrip("/") + "/"):
            return os.path.join(host, *path[len(container.rstrip("/")) + 1:].split("/"))
    return None


# ---------------------------------------------------------------- files
def read_photo(path):
    """((date taken, fraction, UTC offset), has a location) from the photo's own metadata. Opens it read-only."""
    with open(path, "rb") as fh, Image.open(fh) as im:
        if im.format not in ("JPEG", "MPO"):
            return None, None
        ex = im.getexif()
        sub, gps = ex.get_ifd(0x8769), ex.get_ifd(0x8825)
        xmp = im.info.get("xmp") or b""
        if isinstance(xmp, str):
            xmp = xmp.encode("utf-8", "replace")
        # DateTimeOriginal with its fraction and offset, or failing that DateTimeDigitized with its own
        tags = (36867, 0x9291, 0x9011) if sub.get(36867) else (36868, 0x9292, 0x9012)
        return [sub.get(x) for x in tags], bool(gps.get(2) or gps.get(4) or b"GPSLatitude" in xmp)


def create(path, data):
    """Create a new file. 'x' makes the system refuse if it exists, so nothing can be overwritten."""
    with open(path, "xb") as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            os.remove(path)  # ours: we have just created it
            raise


def process(t, maps, apply):
    res = dict(t, status="error")
    try:
        photo = host_path(t["path"], maps)
        if not photo or not os.path.isfile(photo):
            return dict(res, status="missing_file")
        sidecar, stem = photo + ".xmp", os.path.splitext(photo)[0]
        res.update(sidecar=sidecar)
        if any(os.path.lexists(p) for p in (photo + ".XMP", stem + ".xmp", stem + ".XMP")
               if os.path.normcase(p) != os.path.normcase(sidecar)):
            return dict(res, status="has_sidecar")
        exists = os.path.lexists(sidecar)
        date, located = read_photo(photo)
        taken = date and parse_exif(str(date[0] or "").strip("\x00 "))
        data = taken and sidecar_bytes(t["lat"], t["lon"], xmp_date(taken, *date[1:]))
        if exists:
            with open(sidecar, "rb") as f:
                same = data and f.read(len(data) + 1) == data
            if not same:
                return dict(res, status="has_sidecar")
            return dict(res, status="already_written", sha256=hashlib.sha256(data).hexdigest())
        if located is None:
            return dict(res, status="not_jpeg")
        if located:
            return dict(res, status="has_gps")
        if not taken or taken != parse_exif(t["date"]):
            return dict(res, status="date_mismatch", file_date=str(date[0]))
        res.update(sha256=hashlib.sha256(data).hexdigest())
        if apply:
            create(sidecar, data)
        return dict(res, status="written" if apply else "would_write")
    except Exception as e:  # one bad file must not stop the run
        return dict(res, reason=f"{type(e).__name__}: {e}")


def read_state(path):
    out = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass  # half-written last line
    return out


def undo(apply):
    stats = Counter()
    # already_written: exactly our content, e.g. the script was killed before logging it.
    # The last entry for each sidecar counts, as one may have been undone and written again.
    ours = {r["sidecar"]: r for r in read_state(STATE.format("apply"))
            if r["status"] in ("written", "already_written")}
    for r in ours.values():
        if not os.path.isfile(r["sidecar"]):
            stats["already gone"] += 1
            continue
        with open(r["sidecar"], "rb") as f:
            same = hashlib.sha256(f.read()).hexdigest() == r["sha256"]
        if not same:
            stats["changed since, kept"] += 1
            print(f"changed since, kept: {r['sidecar']}")
            continue
        if apply:
            os.remove(r["sidecar"])
        stats["removed" if apply else "would remove"] += 1
    for k, n in stats.items():
        print(f"{n:7d}  {k}")
    if apply:
        print("Add --restart to --apply to write them again.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zip-dir", default="/mnt/sea5t/flickr", help="Folder of the Flickr export zips")
    ap.add_argument("--geo-cache", default="flickr-geo.json", help="Coordinates read from the zips")
    ap.add_argument("--report", default="flickr-check.csv")
    ap.add_argument("--immich-cache", default="immich-index.json")
    ap.add_argument("--search-root", action="append", metavar="HOST=CONTAINER",
                    help="Library root, repeatable; replaces the defaults in immich_favourites.py")
    ap.add_argument("--min-accuracy", type=int, default=12, help="Lowest Flickr accuracy to use (default 12)")
    ap.add_argument("--max-spread", type=float, default=100, help="Metres (default 100)")
    ap.add_argument("--only", metavar="FOLDER", help="Only photos under this host folder")
    ap.add_argument("--limit", type=int, help="Stop after this many photos")
    ap.add_argument("--threads", type=int, default=4, help="Photos read at once (default 4)")
    ap.add_argument("--restart", action="store_true", help="Check photos already in the log again")
    ap.add_argument("--undo", action="store_true", help="Remove the sidecars this script wrote")
    ap.add_argument("--apply", action="store_true", help="Actually write (default is a dry run)")
    args = ap.parse_args()
    if args.undo:
        return undo(args.apply)

    maps = [tuple(m.split("=", 1)) for m in args.search_root] if args.search_root else DEFAULT_MAPS
    geo = load_geo(args.zip_dir, args.geo_cache)
    with open(args.report, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    with open(args.immich_cache, encoding="utf-8") as f:
        assets = json.load(f)["assets"]
    targets, skipped = find_targets(rows, assets, geo, args)
    print(f"{len(geo)} Flickr photos with a location; {len(targets)} library photos matched")
    for k, n in skipped.most_common():
        print(f"{n:7d}  skipped: {k}")

    state = STATE.format("apply" if args.apply else "dryrun")
    # Errors and missing files are tried again
    done = set() if args.restart else {r["path"] for r in read_state(state)
                                       if r["status"] not in ("error", "missing_file")}
    todo = [t for t in targets if t["path"] not in done]
    if args.only:
        root = os.path.join(os.path.normpath(args.only), "")
        todo = [t for t in todo if (host_path(t["path"], maps) or "").startswith(root)]
    todo = todo[:args.limit]
    print(f"{len(done)} already in {state}, {len(todo)} to do", flush=True)

    stats = Counter()
    # The dry-run log is only a report, so --restart may replace it. The apply log is what --undo needs.
    with open(state, "w" if args.restart and not args.apply else "a", encoding="utf-8") as out, \
            ThreadPoolExecutor(args.threads) as pool:
        try:
            for start in range(0, len(todo), 200):  # small batches, so Ctrl-C stops quickly
                for r in pool.map(lambda t: process(t, maps, args.apply), todo[start:start + 200]):
                    out.write(json.dumps(r, ensure_ascii=False) + "\n")
                    out.flush()
                    stats[r["status"]] += 1
                os.fsync(out.fileno())
                print(f"  {min(start + 200, len(todo))}/{len(todo)} {dict(stats)}", flush=True)
        except KeyboardInterrupt:
            print("interrupted; run again to continue from there")
    print()
    for k, n in stats.most_common():
        print(f"{n:7d}  {k}")
    print(f"\nFull log: {state}" + ("" if args.apply else "   (dry run; use --apply to write)"))


if __name__ == "__main__":
    main()
