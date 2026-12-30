#!/usr/bin/env python3
"""List Flickr backup photos that are missing from the Immich library (read-only).

Photos are linked by EXIF date taken, to the second. The Flickr dates come from the cache that
flickr_exif_cache.py builds (flickr-exif.json), so run that first; this script never touches the
slow backup drive except to crawl its file names (cached in flickr-index.json).

Immich metadata for every asset is downloaded once (immich-index.json) and everything else is
done locally. A Flickr photo's date is compared with each asset's localDateTime (the wall-clock
time) and with its dateTimeOriginal (UTC), which covers files where Immich applied a timezone.

Status of each Flickr photo:

  found            an Immich asset has the same date taken
  missing          has a date taken, nothing in Immich has it  <- the ones to copy across
  film_scan        no EXIF date, no name match, but the camera is a Noritsu film scanner: all film
                   scans are known to be in the library, so it is counted as present
  undated_no_name  no EXIF date, and no Immich asset has that file name
  undated_one_name no EXIF date, exactly one Immich asset has that file name (probably there)
  undated_many_names  no EXIF date, several Immich assets share the name (can't tell)

Flickr videos get their own statuses, with a video_ prefix: video_found (same date taken),
video_missing (dated, not in Immich), video_no_name, video_one_name, video_many_names (no date;
by name among Immich video files only). video_one_name / video_many_names mean an existing Immich
video was found, so they are not written to the missing-videos file.

video_in_series is for renamed videos (Sledging-I for MVI_0178.AVI) that can't match by name: the
videos uploaded just before/after it (same month, within 6 hours) matched Immich videos, and
unclaimed Immich videos remain in those folders, so the original is probably there. name_matches
is the number of such candidates; asset_name lists them and asset_path is their folder. These
are treated as present. A video whose title is still its file name is never put in a series.

whatsapp is a WhatsApp image or video (IMG-20160213-WA0003) that is not in Immich. These are not
wanted in the library, so they are counted but left out of every list. Rerun with --restart to reclassify rows already in the CSV.

Videos have no readable EXIF date, so they go through the undated name check, restricted to Immich
video files. The backup script saves whatever Flickr calls the original, so a video may arrive as
a still image. zip_contents.txt (the Flickr export's file list) says
definitively which ids are videos; for ids not in it, videos are guessed from the file extension,
a video extension on the title (-mp4), or a VID/MVI name. An image with no EXIF date that is not a
video is also checked by name, against all Immich files.

Duplicates are not counted either way: several Flickr photos may match one asset and vice versa.
Names are compared loosely (no extension, case or punctuation). name_matches (all rows) says how
many Immich assets share the Flickr file's name, which is a useful hint on a "missing" row.

Writes flickr-check.csv (every photo), flickr-missing.txt (paths of the missing photos, to copy
across), flickr-maybe-missing.txt (undated_no_name photos, to review) and flickr-missing-videos.txt (videos needing attention, tab separated: video_file if the backup
holds the real video and it is missing from Immich; still_image if the backup only holds a poster,
listed whatever its status, so the video must be downloaded from Flickr again; then the CSV
status, the Flickr id, a link that redirects to its page, and the backup path). Rows are
written as it goes; rerunning continues after the photos already in the CSV (--restart starts
over). Nothing is written to Immich or the backup.

    pip install requests pillow
    export IMMICH_API_KEY=xxxx
    ./flickr_exif_cache.py
    ./flickr_check.py --url http://localhost:2283/api
"""
import argparse
import csv
import json
import os
import posixpath
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime

from PIL import Image

from immich_favourites import FlickrIndex, Immich, log

NAME_RE = re.compile(r"^(\d\d)-(\d\d)-(\d\d)-(.+)-(\d+)\.([A-Za-z0-9]+)$")
MONTH_RE = re.compile(r"^(\d{4})-(\d\d)$")
VIDEO_EXT = {"mov", "mp4", "avi", "m4v", "3gp", "mpg", "mpeg", "wmv", "mts", "mkv", "webm", "ogg", "ogv"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "heic", "tif", "tiff", "bmp", "nef", "cr2", "dng"}
STATUSES = ["found", "missing", "film_scan", "undated_no_name", "undated_one_name", "undated_many_names",
            "video_found", "video_missing", "video_no_name", "video_one_name", "video_many_names",
            "video_in_series", "whatsapp"]
VIDEO_STATUS = {"found": "video_found", "missing": "video_missing", "undated_no_name": "video_no_name",
                "undated_one_name": "video_one_name", "undated_many_names": "video_many_names"}
COLUMNS = ["status", "exif_date", "title", "flickr_id", "flickr_path", "name_matches",
           "asset_time", "asset_name", "asset_path", "asset_camera", "asset_link"]


def norm(name):
    """Compare names loosely: no extension, case or punctuation (Flickr turns DSC_3521 into DSC-3521)."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name or "").lower())


TITLE_EXT_RE = re.compile(r"-(" + "|".join(sorted(VIDEO_EXT | IMAGE_EXT)) + r")$", re.I)


def title_ext(title):
    """Flickr titles made from file names keep the extension as a suffix: WP_20160402_001.mp4
    is titled WP-20160402-001-mp4. Returns it (lower case) or ''."""
    m = TITLE_EXT_RE.search(title)
    return m[1].lower() if m else ""


def title_key(f):
    return norm(TITLE_EXT_RE.sub("", f["title"]))


VIDEO_NAME_RE = re.compile(r"^(VID|MVI)[-_ ]?\d", re.I)  # Android VID_2017..., Canon MVI_1234
WHATSAPP_RE = re.compile(r"^(IMG|VID)[-_]\d{8}[-_]WA\d+", re.I)


def is_renamed(title):
    """True if the title was typed by a person. A title that is still the file name (VID-..., MVI-...,
    WP-20150915-..., anything ending -mp4) would have matched by name if the file were in Immich."""
    return not (VIDEO_NAME_RE.match(title) or title_ext(title) or re.match(r"WP[-_]\d{8}", title, re.I))


ZIP_EXT = {}  # Flickr id -> set of extensions, from the Flickr export's file list (zip_contents.txt)
# Videos are title_flickrId.ext, photos title_flickrId_o.ext, untitled photos flickrId_secret_o.ext
ZIP_NAME_RE = re.compile(r"_(\d+)(?:_o)?\.([A-Za-z0-9]+)$")
ZIP_UNTITLED_RE = re.compile(r"^(\d+)_[0-9a-f]{10}_o\.([A-Za-z0-9]+)$")


def load_zip_contents(path):
    """The export's file names (any directory part is ignored) -> {id: {ext, ...}}. An id can
    have several files (e.g. a video and its poster image)."""
    exts = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            name = line.strip().replace("\\", "/").rsplit("/", 1)[-1]
            # An all-digit secret looks like an id, so such a name is recorded under both numbers.
            for m in (ZIP_NAME_RE.search(name), ZIP_UNTITLED_RE.match(name)):
                if m and m[2].lower() not in ("json", "zip"):  # metadata and archives, not photos
                    exts.setdefault(m[1], set()).add(m[2].lower())
    return exts


def flickr_is_video(f):
    """Definitive if the Flickr export lists the photo's id: video iff its real extension is a video
    one. Otherwise guess: a video extension on the file or the title, or a name only videos get
    (VID-..., MVI-...). The backup may have saved a video as a still image."""
    real = ZIP_EXT.get(f.get("fid"))
    if real:
        return bool(real & VIDEO_EXT)
    return (f["ext"] in VIDEO_EXT or title_ext(f["title"]) in VIDEO_EXT
            or bool(VIDEO_NAME_RE.match(f["title"])))


def parse_bound(s, end):
    """YYYY-MM or YYYY-MM-DD -> datetime (start of that month/day, or for end the start of the next)."""
    from datetime import timedelta
    for fmt, step in (("%Y-%m-%d", timedelta(days=1)), ("%Y-%m", None)):
        try:
            d = datetime.strptime(s, fmt)
        except ValueError:
            continue
        if not end:
            return d
        if step:
            return d + step
        return datetime(d.year + d.month // 12, d.month % 12 + 1, 1)
    sys.exit(f"bad date {s!r}: use YYYY-MM or YYYY-MM-DD")


def parse_exif(s):
    """'YYYY:MM:DD HH:MM:SS' -> datetime, or None."""
    try:
        return datetime.strptime(s.strip()[:19], "%Y:%m:%d %H:%M:%S")
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- flickr side
def load_flickr(index, since, until):
    """List of dicts (minute, title, fid, ext, path) for backup files in range, plus count of
    files that don't look like backup photos. 'minute' is only the date in the file's path."""
    if index.files is None:
        index._load()
    items, ignored = [], 0
    for name, dirs in index.files.items():
        for rel in dirs:
            m, fm = NAME_RE.match(name), MONTH_RE.match(os.path.basename(rel))
            if not (m and fm):
                ignored += 1
                continue
            try:
                when = datetime(int(fm[1]), int(fm[2]), int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                ignored += 1
                continue
            if (since and when < since) or (until and when >= until):
                continue
            items.append({"minute": when, "title": m[4], "fid": m[5], "ext": m[6].lower(),
                          # posixpath: the caches are keyed by the server's paths, even on Windows
                          "path": posixpath.join(index.root, rel, name)})
    items.sort(key=lambda f: (f["minute"], f["fid"]))
    return items, ignored


class ExifDates:
    """EXIF date taken of backup files ("" if none), read lazily and cached (slow drive)."""

    def __init__(self, path):
        self.path, self.cache, self.dirty = path, {}, False
        try:
            with open(path) as f:
                self.cache = json.load(f)
        except Exception:
            pass

    def get(self, f):
        if f["path"] not in self.cache:
            date = ""
            try:
                with Image.open(f["path"]) as im:
                    ex = im.getexif()
                    date = (ex.get_ifd(0x8769).get(36867) or ex.get_ifd(0x8769).get(36868)
                            or "")
                    date = str(date).strip().strip("\x00").strip()
                    if date.startswith("0000"):
                        date = ""
            except Exception:
                date = ""  # unreadable or not an image (e.g. video): no EXIF date
            self.cache[f["path"]] = date
            self.dirty = True
        return self.cache[f["path"]]

    def save(self):
        if self.dirty:
            with open(self.path, "w") as f:
                json.dump(self.cache, f)


class Cameras:
    """Camera "make model" read from the EXIF of backup files, only for the few files that need it
    (slow drive). Cached as JSON lines, one appended and flushed per file."""

    def __init__(self, path):
        self.path, self.cache = path, {}
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        k, v = json.loads(line)
                        self.cache[k] = v
                    except ValueError:
                        pass  # half-written last line
        except OSError:
            pass
        self.fh = open(path, "a", encoding="utf-8")

    def get(self, f):
        if f["path"] not in self.cache:
            cam = ""
            try:
                with Image.open(f["path"]) as im:
                    ex = im.getexif()
                    cam = " ".join(str(ex.get(t) or "").strip("\x00 ").strip() for t in (0x010F, 0x0110)).strip()
            except Exception:
                pass
            self.cache[f["path"]] = cam
            self.fh.write(json.dumps([f["path"], cam]) + "\n")
            self.fh.flush()
        return self.cache[f["path"]]


def is_film_scan(camera):
    return "noritsu" in camera.lower()


# ---------------------------------------------------------------- immich side
def slim(a):
    e = a.get("exifInfo") or {}
    return {"id": a["id"], "local": a.get("localDateTime"), "utc": e.get("dateTimeOriginal"),
            "name": a.get("originalFileName"), "path": a.get("originalPath"),
            "camera": " ".join(x for x in (e.get("make"), e.get("model")) if x)}


def load_assets(im, cache_path, refetch):
    """Every Immich asset (slimmed), downloaded once and cached."""
    if not refetch and os.path.exists(cache_path):
        with open(cache_path) as f:
            c = json.load(f)
        if c.get("url") == im.url:
            log(f"{len(c['assets'])} Immich assets loaded from {cache_path} "
                f"({(time.time() - c['built']) / 86400:.1f} days old, --refetch to update)")
            return c["assets"]
    assets, page, t0 = {}, 1, time.time()
    while page:
        r = im._req("POST", "/search/metadata",
                    json={"size": 1000, "withExif": True, "page": page}).json()["assets"]
        for a in r["items"]:
            assets[a["id"]] = slim(a)
        page = int(r["nextPage"]) if r.get("nextPage") else 0
        log(f"  downloaded {len(assets)} assets, {time.time() - t0:.0f}s")
    assets = list(assets.values())
    tmp = cache_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"url": im.url, "built": time.time(), "assets": assets}, f)
    os.replace(tmp, cache_path)
    return assets


def is_video(a):
    return (a["name"] or "").rsplit(".", 1)[-1].lower() in VIDEO_EXT


def to_dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None, microsecond=0)
    except (ValueError, AttributeError):
        return None


def build_indexes(assets):
    """(by_second, by_name): second -> assets (matching either local or UTC time), norm name -> assets."""
    by_second, by_name = defaultdict(list), defaultdict(list)
    for a in assets:
        seen = set()
        for t in (to_dt(a["local"]), to_dt(a["utc"])):
            if t and t not in seen:
                seen.add(t)
                by_second[t].append(a)
        by_name[norm(a["name"])].append(a)
    return by_second, by_name


# ---------------------------------------------------------------- matching
def classify(f, date, by_second, by_name):
    """-> (status, asset or None, number of assets with the same name)."""
    names = by_name.get(title_key(f), [])
    taken = parse_exif(date)
    if taken:
        hits = by_second.get(taken)
        return ("found", hits[0], len(names)) if hits else ("missing", None, len(names))
    if flickr_is_video(f):
        # Videos are rare and have no readable EXIF date: only other videos can be the same file.
        names = [a for a in names if is_video(a)]
    if not names:
        return "undated_no_name", None, 0
    if len(names) == 1:
        return "undated_one_name", names[0], 1
    return "undated_many_names", names[0], len(names)


SERIES_WINDOW = 6 * 3600  # seconds: how close in upload time a neighbouring video must be


def find_series(flickr, exif, by_second, by_name, all_assets):
    """Renamed videos (Flickr title "Sledging-I" for MVI_0178.AVI) can't be matched by name. But
    they are uploaded in a batch with videos that did match, and the originals sit in the same
    folder. For each undated video with no name match, find the matched videos just before and
    after it (same backup month, within SERIES_WINDOW) and return
    {flickr path: (unclaimed Immich videos in those assets' folders)}. Videos that already
    matched some Flickr video (by name or date) are 'claimed' and not offered again."""
    vids, claimed = [], set()
    for f in flickr:
        if not flickr_is_video(f):
            continue
        status, a, _ = classify(f, exif.cache[f["path"]], by_second, by_name)
        names = [a] if a else []
        if status == "undated_many_names":
            names = [x for x in by_name.get(title_key(f), []) if is_video(x)]
        claimed.update(x["id"] for x in names)
        vids.append((f, status, a))
    by_dir = defaultdict(list)
    for a in all_assets:
        if is_video(a) and a["path"]:
            by_dir[os.path.dirname(a["path"])].append(a)

    def anchor(v):  # (flickr video, status, asset) -> its Immich folder, if it matched one
        return os.path.dirname(v[2]["path"]) if v[2] and v[2]["path"] else None

    result = {}
    for i, (f, status, _) in enumerate(vids):
        if status != "undated_no_name" or not is_renamed(f["title"]):
            continue
        dirs = set()
        for rng in (range(i - 1, -1, -1), range(i + 1, len(vids))):
            for j in rng:
                g = vids[j][0]
                if (os.path.dirname(g["path"]) != os.path.dirname(f["path"])
                        or abs((g["minute"] - f["minute"]).total_seconds()) > SERIES_WINDOW):
                    break
                d = anchor(vids[j])
                if d:
                    dirs.add(d)
                    break
        cands = [a for d in sorted(dirs) for a in by_dir[d] if a["id"] not in claimed]
        if cands:
            result[f["path"]] = cands
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("IMMICH_URL", "http://localhost:2283/api"),
                    help="Immich API base URL (ends in /api)")
    ap.add_argument("--api-key", default=os.environ.get("IMMICH_API_KEY"))
    ap.add_argument("--web-url", help="Immich web UI base URL for links (default: --url without /api)")
    ap.add_argument("--flickr-root", default="/mnt/disk/flickrBackup/jamie/")
    ap.add_argument("--flickr-cache", default="flickr-index.json")
    ap.add_argument("--reindex-flickr", action="store_true", help="Re-crawl the Flickr backup")
    ap.add_argument("--since", help="First month/day to check, YYYY-MM or YYYY-MM-DD (default: everything)")
    ap.add_argument("--until", help="Last month/day to check, inclusive (default: everything)")
    ap.add_argument("--exif-cache", default="flickr-exif.json")
    ap.add_argument("--zip-contents", default="zip_contents.txt",
                    help="list of the files in the Flickr export (title_flickrId.ext), used to tell "
                         "which Flickr ids are really videos")
    ap.add_argument("--camera-cache", default="flickr-camera.jsonl")
    ap.add_argument("--immich-cache", default="immich-index.json")
    ap.add_argument("--refetch", action="store_true", help="Download the Immich metadata again")
    ap.add_argument("--report", default="flickr-check.csv",
                    help="CSV of every Flickr photo and its result; rows are written as it goes and "
                         "photos already in it are skipped, so a rerun continues where it stopped")
    ap.add_argument("--restart", action="store_true", help="Overwrite the report and start from scratch")
    ap.add_argument("--missing-list", default="flickr-missing.txt")
    ap.add_argument("--maybe-list", default="flickr-maybe-missing.txt")
    ap.add_argument("--missing-videos", default="flickr-missing-videos.txt")
    args = ap.parse_args()

    if not args.api_key:
        sys.exit("Set IMMICH_API_KEY or pass --api-key")
    web = (args.web_url or re.sub(r"/api/?$", "", args.url)).rstrip("/")
    since = parse_bound(args.since, False) if args.since else None
    until = parse_bound(args.until, True) if args.until else None

    index = FlickrIndex(args.flickr_root, args.flickr_cache, args.reindex_flickr, None)
    flickr, ignored = load_flickr(index, since, until)
    if not flickr:
        sys.exit("no Flickr backup photos in that range")
    if os.path.exists(args.zip_contents):
        ZIP_EXT.update(load_zip_contents(args.zip_contents))
        known = sum(1 for f in flickr if f["fid"] in ZIP_EXT)
        log(f"{len(ZIP_EXT)} ids in {args.zip_contents}; {known} of {len(flickr)} backup files "
            f"found there, the rest use name heuristics for videos")
    else:
        log(f"{args.zip_contents} not found: guessing which files are videos from their names")
    exif = ExifDates(args.exif_cache)
    uncached = sum(1 for f in flickr if f["path"] not in exif.cache)
    if uncached:
        sys.exit(f"{uncached} of {len(flickr)} Flickr files have no entry in {args.exif_cache}: "
                 f"run flickr_exif_cache.py first")
    log(f"{len(flickr)} Flickr backup files ({ignored} other files ignored)")

    assets = load_assets(Immich(args.url, args.api_key), args.immich_cache, args.refetch)
    by_second, by_name = build_indexes(assets)
    series = find_series(flickr, exif, by_second, by_name, assets)

    # Resume: photos already in the report are skipped and the rest appended.
    done = set()
    exists = os.path.exists(args.report) and os.path.getsize(args.report) > 0
    if exists and not args.restart:
        with open(args.report, newline="", encoding="utf-8") as fh:
            rd = csv.DictReader(fh)
            if rd.fieldnames != COLUMNS:
                sys.exit(f"{args.report} has different columns (older version?): move it aside "
                         f"or pass --restart to overwrite it")
            done = {row["flickr_path"] for row in rd}
    new_file = args.restart or not exists
    cameras = Cameras(args.camera_cache)
    todo = [f for f in flickr if f["path"] not in done]
    log(f"{len(done)} photos already in {args.report}, {len(todo)} to do")

    with open(args.report, "w" if new_file else "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new_file:
            w.writerow(COLUMNS)
        try:
            for i, f in enumerate(todo, 1):
                date = exif.cache[f["path"]]
                status, a, n = classify(f, date, by_second, by_name)
                if flickr_is_video(f):
                    status = VIDEO_STATUS[status]
                    if status == "video_no_name" and f["path"] in series:
                        cands = series[f["path"]]
                        status, n = "video_in_series", len(cands)
                        a = {"local": "", "name": "; ".join(c["name"] for c in cands[:10]),
                             "path": os.path.dirname(cands[0]["path"]), "camera": "", "id": None}
                if (status in ("missing", "undated_no_name", "video_missing", "video_no_name")
                        and WHATSAPP_RE.match(f["title"])):
                    status = "whatsapp"
                cam = ""
                if status == "undated_no_name":
                    # No date and no name match: read the camera (slow, so only these files).
                    cam = cameras.get(f)
                    if is_film_scan(cam):
                        status = "film_scan"
                w.writerow([status, date, f["title"], f["fid"], f["path"], n,
                            a["local"] if a else "", a["name"] if a else "", a["path"] if a else "",
                            a["camera"] if a else cam, f"{web}/photos/{a['id']}" if a and a["id"] else ""])
                fh.flush()
                if i % 500 == 0:
                    os.fsync(fh.fileno())
                    log(f"  {i}/{len(todo)} done")
        except KeyboardInterrupt:
            log("interrupted; run again to continue from there")
        finally:
            fh.flush()
            os.fsync(fh.fileno())

    # Summary and missing list come from the whole report, including earlier runs.
    counts, missing, maybe, videos = Counter(), [], [], []
    with open(args.report, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            counts[row["status"]] += 1
            if row["status"] == "whatsapp":
                continue  # not wanted in the library: counted, but not in any list
            ext = row["flickr_path"].rsplit(".", 1)[-1].lower()
            absent = row["status"] in ("video_missing", "video_no_name", "missing", "undated_no_name")
            # video_one_name / video_many_names matched an existing Immich video file by name
            present = row["status"] in ("video_one_name", "video_many_names", "video_in_series")
            if flickr_is_video({"ext": ext, "title": row["title"], "fid": row["flickr_id"]}):
                # A video saved as a still image is only a poster: it has to be downloaded again
                # whether or not the library has the video. A real video file is listed if absent.
                kind = "video_file" if ext in VIDEO_EXT else "still_image"
                if absent or (kind == "still_image" and not present):
                    videos.append(f"{kind}\t{row['status']}\t{row['flickr_id']}\t"
                                  f"https://www.flickr.com/photo.gne?id={row['flickr_id']}\t"
                                  f"{row['flickr_path']}\n")
            elif row["status"] == "missing":
                missing.append(row["flickr_path"])
            elif row["status"] == "undated_no_name":
                maybe.append(row["flickr_path"])
    with open(args.missing_list, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(p + "\n" for p in missing))
    with open(args.maybe_list, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(p + "\n" for p in maybe))
    with open(args.missing_videos, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(videos))

    print()
    for s in STATUSES:
        print(f"{s:>20} {counts[s]:>8}")
    print(f"{'total':>20} {sum(counts.values()):>8}")
    print(f"\nFull results: {args.report}; missing photos listed in {args.missing_list}, "
          f"possibly missing in {args.maybe_list}, missing videos in {args.missing_videos}")


if __name__ == "__main__":
    main()
