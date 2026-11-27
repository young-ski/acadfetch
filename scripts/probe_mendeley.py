"""Print what the Mendeley Data public API says about a dataset.

Usage::

    python scripts/probe_mendeley.py hpk9j8pykh        # latest version
    python scripts/probe_mendeley.py hpk9j8pykh 1      # pinned version

The adapter talks to the same endpoints with the shared ``Client``; this script
exists to see their raw shape while working on it. It has no dependencies.
"""

from __future__ import annotations

import json
import sys
import urllib.request

BASE = "https://data.mendeley.com/public-api/datasets"
HEADERS = {"User-Agent": "acadfetch-probe/0.1", "Accept": "application/json"}


def get(url: str):  # noqa: ANN201
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def main(argv: list[str]) -> int:
    if not 1 <= len(argv) <= 2:
        print(__doc__)
        return 2
    dataset = argv[0]
    version = argv[1] if len(argv) > 1 else ""
    payload = get(f"{BASE}/{dataset}/snapshot" + (f"/{version}" if version else ""))
    version = str(payload.get("version") or version)
    print(f"doi      : {payload.get('doi')}")
    print(f"title    : {payload.get('name')}")
    print(f"version  : {version}")
    print(f"licence  : {(payload.get('licence') or {}).get('short_name')}")
    print(f"confident: {payload.get('is_confidential')}")
    folders = get(f"{BASE}/{dataset}/folders/{version}")
    print(f"folders  : {len(folders)}")
    for folder in folders[:10]:
        print(f"  {folder.get('parent_id') or '-':<36} {folder.get('name')}")
    for folder_id in ["root", *(folder["id"] for folder in folders)]:
        files = get(
            f"{BASE}/{dataset}/files?folder_id={folder_id}&version={version}&$start=0&$limit=1000"
        )
        print(f"files in {folder_id}: {len(files)}")
        for item in files[:5]:
            print(f"  {item.get('size'):>10}  {item.get('filename')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
