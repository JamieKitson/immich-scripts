
#!/usr/bin/env python3

import requests
import csv
import getpass
import json
import math
import os
import re
import struct
from collections import Counter
from urllib.parse import urljoin

# Immich connection
BASE_URL = "http://192.168.1.4:2283"

API_KEY = os.environ.get("IMMICH_API_KEY")

if not API_KEY:
    API_KEY = getpass.getpass("Immich API key: ")

PAGE_SIZE = 1000

session = requests.Session()
session.headers.update({"x-api-key": API_KEY})


def api_get(endpoint):
    r = session.get(
        urljoin(BASE_URL.rstrip("/") + "/", "api/" + endpoint)
    )
    r.raise_for_status()
    return r.json()


def api_post(endpoint, data):
    r = session.post(
        urljoin(BASE_URL.rstrip("/") + "/", "api/" + endpoint),
        json=data
    )
    r.raise_for_status()
    return r.json()


# Retrieve albums
print("\nRetrieving albums...")
albums = api_get("albums")

albums.sort(key=lambda a: a.get("albumName", "").lower())

print("\n  0. Favourites")

for i, album in enumerate(albums):
    print(
        f"{i + 1:3}. {album.get('albumName', 'Unnamed')} "
        f"({album.get('assetCount', '?')} assets)"
    )

choice = int(input("\nSelect number: "))

if not 0 <= choice <= len(albums):
    raise SystemExit("Invalid selection")

if choice == 0:
    search_filter = {"isFavorite": True}
    selection_name = "Favourites"
else:
    album = albums[choice - 1]
    search_filter = {"albumIds": [album["id"]]}
    selection_name = album.get("albumName", "album")

print(f"\nScanning: {selection_name}")

# Retrieve all assets, including EXIF information
assets = []
page = 1

while True:
    result = api_post("search/metadata", {
        **search_filter,
        "page": page,
        "size": PAGE_SIZE,
        "withExif": True
    })

    # "assets" is a paging object: {"items": [...], "nextPage": ..., ...}
    batch = result["assets"]
    assets.extend(batch["items"])

    print(f"Retrieved {len(assets)} assets...")

    if not batch.get("nextPage"):
        break

    page = int(batch["nextPage"])

# Extract camera and lens information
cameras = Counter()
lenses = Counter()

for asset in assets:
    exif = asset.get("exifInfo") or {}

    make = (exif.get("make") or "").strip()
    model = (exif.get("model") or "").strip()
    lens = (exif.get("lensModel") or "").strip()

    if make and model:
        camera = f"{make} {model}"
    elif model:
        camera = model
    elif make:
        camera = make
    else:
        camera = "Unknown"

    cameras[camera] += 1
    lenses[lens or "Unknown"] += 1


# The Immich API only gives the real focal length, so the 35mm equivalent is
# read from the EXIF block at the start of each original file
FOCAL_CACHE = "immich-camera-stats-focal35.jsonl"
HEADER_BYTES = 256 * 1024
BINS_PER_OCTAVE = 2  # each bin spans a factor of sqrt(2), centred on 24, 35, 49, 70...


def parse_focal35(data):
    """Return FocalLengthIn35mmFilm from the start of an image file, or None."""
    # TIFF-based files start with the TIFF header, JPEG and HEIC embed it
    starts = [0] + [m.end() for m in re.finditer(rb"Exif\x00\x00", data)]

    for start in starts:
        tiff = data[start:]
        order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
        if not order:
            continue

        def read(fmt, offset):
            return struct.unpack_from(order + fmt, tiff, offset)[0]

        def find_tag(ifd, wanted):
            for n in range(read("H", ifd)):
                entry = ifd + 2 + n * 12
                if read("H", entry) == wanted:
                    # SHORT (type 3) or LONG, stored inline
                    return read("H" if read("H", entry + 2) == 3 else "I", entry + 8)
            return None

        try:
            exif_ifd = find_tag(read("I", 4), 0x8769)
            if exif_ifd:
                value = find_tag(exif_ifd, 0xA405)
                if value:  # 0 means unknown
                    return value
        except struct.error:  # points past the part we downloaded
            pass

    return None


def fetch_focal35(asset_id):
    url = urljoin(BASE_URL.rstrip("/") + "/", f"api/assets/{asset_id}/original")

    with session.get(url, headers={"Range": f"bytes=0-{HEADER_BYTES - 1}"},
                     stream=True, timeout=60) as r:
        r.raise_for_status()
        data = b""
        # stop early even if the server ignores the Range header
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) >= HEADER_BYTES:
                break

    return parse_focal35(data[:HEADER_BYTES])


def load_focal_cache():
    cache = {}
    if os.path.exists(FOCAL_CACHE):
        with open(FOCAL_CACHE, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    cache[row["id"]] = row["focal35"]
                except ValueError:  # half-written last line
                    pass
    return cache


def get_focal_lengths(assets):
    cache = load_focal_cache()
    todo = [a for a in assets
            if a.get("type") == "IMAGE" and a["id"] not in cache]

    print(f"\nReading focal lengths from {len(todo)} files "
          f"({len(cache)} already cached)...")

    failed = 0

    with open(FOCAL_CACHE, "a+", encoding="utf-8") as out:
        # don't append onto a half-written line
        if out.tell():
            out.seek(out.tell() - 1)
            if out.read(1) != "\n":
                out.write("\n")

        for i, asset in enumerate(todo, 1):
            try:
                value = fetch_focal35(asset["id"])
            except requests.RequestException as e:
                failed += 1  # not cached, so the next run retries it
                print(f"Failed {asset.get('originalFileName', asset['id'])}: {e}")
                continue

            cache[asset["id"]] = value
            out.write(json.dumps({"id": asset["id"], "focal35": value}) + "\n")
            out.flush()
            os.fsync(out.fileno())

            if i % 100 == 0:
                print(f"Read {i}/{len(todo)}...")

    if failed:
        print(f"{failed} files could not be read and are counted as Unknown")

    return cache


def focal_bin(focal):
    return round(BINS_PER_OCTAVE * math.log2(focal / 35))


def bin_label(n):
    low = 35 * 2 ** ((n - 0.5) / BINS_PER_OCTAVE)
    high = 35 * 2 ** ((n + 0.5) / BINS_PER_OCTAVE)
    return f"{math.ceil(low)}-{math.floor(high)} mm"


try:
    focals = get_focal_lengths(assets)
except KeyboardInterrupt:
    raise SystemExit("\nStopped. Run again to carry on from here.")

bins = Counter()
unknown = 0

for asset in assets:
    focal = focals.get(asset["id"])
    if focal:
        bins[focal_bin(focal)] += 1
    else:
        unknown += 1

# In focal length order, keeping empty bins so the log scale stays even
focal_rows = []
if bins:
    focal_rows = [(bin_label(n), bins[n])
                  for n in range(min(bins), max(bins) + 1)]
if unknown:
    focal_rows.append(("Unknown", unknown))


def show_results(title, counts, rows=None):
    print(f"\n{'=' * 65}")
    print(title)
    print("=" * 65)

    total = sum(counts.values())

    for name, count in rows if rows is not None else counts.most_common():
        percentage = count / total * 100 if total else 0
        print(f"{count:6}  {percentage:6.1f}%  {name}")

    print("-" * 65)
    print(f"{total:6}  100.0%  TOTAL")


show_results("CAMERA BREAKDOWN", cameras)
show_results("LENS BREAKDOWN", lenses)
show_results("FOCAL LENGTH BREAKDOWN (35mm equivalent)",
             Counter(dict(focal_rows)), focal_rows)

# Export CSV
filename = "immich-camera-stats"

for category, rows in [
    ("camera", cameras.most_common()),
    ("lens", lenses.most_common()),
    ("focal35", focal_rows)
]:
    with open(f"{filename}-{category}.csv", "w", newline="",
              encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["Name", "Count", "Percentage"])

        total = sum(count for _, count in rows)

        for name, count in rows:
            writer.writerow([
                name,
                count,
                round(count / total * 100, 2) if total else 0
            ])

print("\nCSV files created:")
print(f"{filename}-camera.csv")
print(f"{filename}-lens.csv")
print(f"{filename}-focal35.csv")
