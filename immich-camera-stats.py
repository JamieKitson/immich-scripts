
#!/usr/bin/env python3

import requests
import csv
import getpass
import os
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


def show_results(title, counts):
    print(f"\n{'=' * 65}")
    print(title)
    print("=" * 65)

    total = sum(counts.values())

    for name, count in counts.most_common():
        percentage = count / total * 100 if total else 0
        print(f"{count:6}  {percentage:6.1f}%  {name}")

    print("-" * 65)
    print(f"{total:6}  100.0%  TOTAL")


show_results("CAMERA BREAKDOWN", cameras)
show_results("LENS BREAKDOWN", lenses)

# Export CSV
filename = "immich-camera-stats"

for category, counts in [
    ("camera", cameras),
    ("lens", lenses)
]:
    with open(f"{filename}-{category}.csv", "w", newline="",
              encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["Name", "Count", "Percentage"])

        total = sum(counts.values())

        for name, count in counts.most_common():
            writer.writerow([
                name,
                count,
                round(count / total * 100, 2) if total else 0
            ])

print("\nCSV files created:")
print(f"{filename}-camera.csv")
print(f"{filename}-lens.csv")
