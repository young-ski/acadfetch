"""Mendeley Data adapter.

``data.mendeley.com`` is Elsevier's public data repository; its DOIs use the
``10.17632`` prefix. The public API is keyed by the DOI suffix rather than the
DOI itself, answers plain JSON over the same host, and publishes a
``sha256_hash`` per file plus the ``size``, which is what makes verification
possible here.

Every request carries ``Accept`` for a plain JSON body. Files live in a folder
tree (``/folders/{version}``) and are listed per folder, including ``root``; the
folder path is kept in the local name so two ``data.csv`` in different folders
do not become ``data.csv`` and ``data (2).csv`` in one directory.

A confidential record needs a token with a user behind it: the files endpoint
answers 403 (or ``{"error":403}``) and that becomes the ``mendeley-login`` hint.
Download URLs get a per-run cache key, because the gateway sometimes caches a
502 under the bare URL.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import urllib.parse
from dataclasses import dataclass

from .. import naming
from ..client import Client
from ..errors import HttpError, SourceError
from .base import File, Record

BASE = "https://data.mendeley.com"
SNAPSHOT = BASE + "/public-api/datasets/{id}/snapshot"
SNAPSHOT_VERSION = SNAPSHOT + "/{version}"
FOLDERS = BASE + "/public-api/datasets/{id}/folders/{version}"
FILES = (
    BASE + "/public-api/datasets/{id}/files"
    "?folder_id={folder}&version={version}&$start={start}&$limit={limit}"
)
FILE = BASE + "/public-api/datasets/{id}/files/{file}"

#: The API pages a folder at 1000 files; a full page means "ask for the next".
PAGE = 1000
#: Folder names are capped before the file name, so the basename survives the
#: 180-character local limit. A digest of the full path keeps truncated hints
#: distinct instead of letting two deep folders collide.
FOLDER_HINT = 60

_ID = r"[a-z0-9]{4,32}"
_DOI = re.compile(rf"^10\.17632/(?P<id>{_ID})(?:\.(?P<version>\d+))?$", re.I)
_SHORT = re.compile(rf"^mendeley:(?P<id>{_ID})(?:\.(?P<version>\d+))?$", re.I)
_DATASET_URL = re.compile(
    rf"^https?://(?:www\.)?data\.mendeley\.com/datasets/(?P<id>{_ID})"
    rf"(?:/(?P<version>\d+))?(?:/files/(?P<file>[\w-]+))?/?$",
    re.I,
)
_FILE_URL = re.compile(
    rf"^https?://(?:www\.)?data\.mendeley\.com/public-files/datasets/(?P<id>{_ID})"
    rf"/files/(?P<file>[\w-]+)/file_(?:downloaded|viewed)/?$",
    re.I,
)


@dataclass(frozen=True)
class Ref:
    dataset: str
    version: int | None = None
    file: str | None = None


def match(target: str) -> Ref | None:
    for pattern in (_DOI, _SHORT, _DATASET_URL, _FILE_URL):
        hit = pattern.match(target.strip())
        if hit is None:
            continue
        version = hit.groupdict().get("version")
        return Ref(
            dataset=hit.group("id").lower(),
            version=int(version) if version else None,
            file=hit.groupdict().get("file"),
        )
    return None


def _license(payload: dict) -> str:
    """The short id Zenodo-style files carry (``cc-by-4.0``), not the prose."""
    lic = payload.get("licence")
    if isinstance(lic, dict):
        lic = lic.get("short_name") or lic.get("url") or lic.get("id")
    if not isinstance(lic, str) or not lic:
        return ""
    return "-".join(lic.strip().lower().split())


def _hint(path: str) -> str:
    flat = path.replace("/", "__")
    if len(flat) <= FOLDER_HINT:
        return flat
    digest = hashlib.sha256(path.encode("utf-8", "replace")).hexdigest()[:6]
    return flat[: FOLDER_HINT - 8].rstrip("_") + "~" + digest


def _name(folder: str, filename: str) -> str:
    if not folder:
        return naming.sanitize(filename)
    return naming.sanitize(f"{_hint(folder)}__{filename}")


def _bust(url: str) -> str:
    """Give every run its own cache key on the download gateway.

    ``public-files`` is Cloudflare in front of S3 and sometimes answers 502.
    Those answers can sit in an edge cache under the bare URL, so a retry of the
    same string keeps hitting the same bad entry. The gateway ignores unknown
    query parameters; a per-run one lets each run land on a fresh key.
    """
    separator = "&" if urllib.parse.urlsplit(url).query else "?"
    return f"{url}{separator}_mendeley={secrets.token_hex(4)}"


def _file(item: dict, folder: str = "") -> File | None:
    details = item.get("content_details") or {}
    url = details.get("download_url") or item.get("download_url")
    name = item.get("filename") or item.get("name")
    if not url or not name:
        return None
    size = item.get("size")
    if size is None:
        size = details.get("size")
    digest = details.get("sha256_hash") or item.get("sha256_hash")
    return File(
        url=_bust(str(url)),
        name=_name(folder, str(name)),
        size=int(size) if isinstance(size, (int, float)) else None,
        checksum=f"sha256:{digest}" if digest else None,
    )


def _not_public(dataset: str, code: object) -> SourceError:
    return SourceError(
        f"files of dataset {dataset} are not public (API said {code}); open it in a "
        "browser, request access if needed, then retry with "
        "--header 'Authorization: Bearer <token>' (or set $MENDELEY_TOKEN)"
    )


def _check(payload: object, dataset: str) -> None:
    """The API answers a permission problem as 200 plus ``{"error":403}``."""
    if not isinstance(payload, dict) or "error" not in payload:
        return
    code = payload.get("error")
    if code in (401, 403):
        raise _not_public(dataset, code)
    raise SourceError(f"unexpected answer for dataset {dataset}: {payload!r}")


def _paths(payload: object) -> dict[str, str]:
    """folder id -> slash-separated path, walking ``parent_id`` up."""
    folders = {
        str(item["id"]): item
        for item in (payload if isinstance(payload, list) else [])
        if isinstance(item, dict) and item.get("id")
    }
    paths: dict[str, str] = {}
    for folder_id in folders:
        parts: list[str] = []
        seen: set[str] = set()
        cursor: str | None = folder_id
        while cursor and cursor in folders and cursor not in seen:
            seen.add(cursor)
            parts.append(str(folders[cursor].get("name") or "folder"))
            cursor = folders[cursor].get("parent_id")
        paths[folder_id] = "/".join(reversed(parts))
    return paths


def _listing(client: Client, dataset: str, version: int, folder: str) -> list[dict]:
    items: list[dict] = []
    start = 0
    while True:
        page = client.get_json(
            FILES.format(id=dataset, folder=folder, version=version, start=start, limit=PAGE)
        )
        _check(page, dataset)
        if not isinstance(page, list):
            raise SourceError(f"unexpected file listing for {dataset} (folder {folder})")
        items.extend(item for item in page if isinstance(item, dict))
        if len(page) < PAGE:
            return items
        start += PAGE


def _files(client: Client, dataset: str, version: int) -> list[File]:
    try:
        folders = client.get_json(FOLDERS.format(id=dataset, version=version))
    except HttpError as exc:
        if exc.status in (401, 403):
            raise _not_public(dataset, exc.status) from exc
        raise
    _check(folders, dataset)
    paths = _paths(folders)
    found: list[File] = []
    # ``root`` first, then folders in path order, so a listing is reproducible.
    for folder in ["root", *sorted(paths, key=lambda fid: paths[fid])]:
        path = "" if folder == "root" else paths[folder]
        for item in _listing(client, dataset, version, folder):
            built = _file(item, path)
            if built is not None:
                found.append(built)
    return found


def resolve(client: Client, target: str) -> Record:
    ref = match(target)
    if ref is None:
        raise SourceError(f"not a Mendeley Data reference: {target}")

    if ref.version is None:
        payload = client.get_json(SNAPSHOT.format(id=ref.dataset))
    else:
        payload = client.get_json(SNAPSHOT_VERSION.format(id=ref.dataset, version=ref.version))

    try:
        version = ref.version or int(payload.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    if not version:
        raise SourceError(f"dataset {ref.dataset} has no usable version")

    if payload.get("is_metadata_only"):
        raise SourceError(f"dataset {ref.dataset} is metadata only; it has no files")

    if ref.file:
        try:
            item = client.get_json(FILE.format(id=ref.dataset, file=ref.file))
        except HttpError as exc:
            if exc.status in (401, 403):
                raise _not_public(ref.dataset, exc.status) from exc
            raise
        _check(item, ref.dataset)
        built = _file(item) if isinstance(item, dict) else None
        if built is None:
            raise SourceError(f"file {ref.file} of dataset {ref.dataset} is not downloadable")
        files = [built]
    else:
        files = _files(client, ref.dataset, version)

    if not files:
        raise SourceError(f"dataset {ref.dataset} publishes no downloadable files")

    return Record(
        source="mendeley",
        target=target,
        files=files,
        title=" ".join(str(payload.get("name") or "").split()),
        doi=str(payload.get("doi") or ""),
        license=_license(payload),
        publisher="Mendeley Data",
        version=str(version),
        landing=f"{BASE}/datasets/{ref.dataset}/{version}",
    )
