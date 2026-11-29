# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Editable desktop snapshots accompanying the rendered iPhone library."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from anki._backend import RustBackend
from anki.collection import Collection
from aqt.practice_sync import catalog_signature, meta, prepare, put_meta, request


def file_hash(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def native_package(col: Collection, cache: Path, signature: str) -> Path:
    cache.mkdir(exist_ok=True)
    pkg = cache / (signature + ".colpkg")
    if pkg.exists():
        return pkg
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        snapshot = Path(folder) / "copy.anki2"
        # VACUUM INTO takes a consistent copy through Anki's existing connection.
        # Exporting from the copy lets the running collection stay open.
        col.db.all("VACUUM INTO ?", str(snapshot))
        backend = RustBackend()
        backend.open_collection(
            collection_path=str(snapshot),
            media_folder_path=str(col.media.dir()),
            media_db_path=str(Path(folder) / "media.db2"),
        )
        out = Path(folder) / "source.colpkg"
        backend.export_collection_package(
            out_path=str(out), include_media=True, legacy=False
        )
        out.replace(pkg)
    return pkg


def stage_remote(
    config: dict, remote: dict, cache: Path
) -> tempfile.TemporaryDirectory:
    if not remote.get("desktop"):
        raise ValueError(
            "The source Mac is preparing the editable copy. Sync again shortly."
        )
    cache.mkdir(exist_ok=True)
    staging = tempfile.TemporaryDirectory(dir=cache)
    root = Path(staging.name)
    try:
        endpoint = urlsplit(config["server"])
        if not endpoint.hostname or endpoint.scheme != "https":
            raise ValueError("The sync server requires HTTPS.")
        with closing(
            http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=300)
        ) as conn:
            conn.request(
                "GET",
                "/v1/desktop",
                headers={
                    "Authorization": "Bearer " + config["token"],
                    "X-Donkie-Sync": "2",
                },
            )
            res = conn.getresponse()
            if (
                res.status != 200
                or res.getheader("ETag") != '"' + remote["desktop"] + '"'
            ):
                raise ValueError("The library changed during download. Sync again.")
            file = root / "source.colpkg"
            with file.open("wb") as dst:
                shutil.copyfileobj(res, dst, 1024 * 1024)
        if file_hash(file) != remote["desktop"]:
            raise ValueError("The desktop library download was interrupted.")
        (root / "collection.media").mkdir()
        RustBackend().import_collection_package(
            col_path=str(root / "collection.anki2"),
            backup_path=str(file),
            media_folder=str(root / "collection.media"),
            media_db=str(root / "collection.media.db2"),
        )
        return staging
    except BaseException:
        staging.cleanup()
        raise


def local_meta(path: Path, key: str) -> str:
    with closing(sqlite3.connect(path)) as db:
        return meta(db, key)


def remember(
    path: Path,
    signature: str,
    revision: str,
    desktop: str = "",
    native_seq: int | None = None,
) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        put_meta(db, "signature", signature)
        put_meta(db, "server_revision", revision)
        put_meta(db, "server_desktop", desktop)
        if native_seq is not None:
            put_meta(db, "native_seq", str(native_seq))


def plan(col, config, cache, path):
    remote = request(config, "/v1/catalog")
    if remote["library"] != config["library"]:
        raise ValueError("The account and local library do not match.")
    signature = catalog_signature(col)
    last = local_meta(path, "signature")
    base = local_meta(path, "server_revision")
    desktop = local_meta(path, "server_desktop")
    source_changed = bool(
        desktop and remote["desktop"] and desktop != remote["desktop"]
    )
    if remote["revision"] and (remote["revision"] != base or source_changed):
        if base and last != signature:
            raise ValueError(
                "This Mac and the cloud library both have edits. Your local collection is saved. Export those edits before opening the cloud library in a new profile."
            )
        if (
            not base
            and not config.get("existing_owner")
            and col.db.scalar("SELECT count(*) FROM notes")
        ):
            raise ValueError(
                "This profile already has cards. Open a new, empty profile to download this Google account’s library."
            )
        if not (not base and config.get("existing_owner")):
            return ("download", remote, signature)
        # The existing owner was authenticated to this exact library prior to first Google sign-in.
        remember(path, last, remote["revision"], remote["desktop"])
        base = remote["revision"]
    if (
        remote.get("incremental") == 2
        and remote["desktop"]
        and remote["revision"] == base
    ):
        from aqt import practice_delta

        return practice_delta.plan(col, config, cache, path, remote, signature, last)
    if signature == last and remote["desktop"] and remote["revision"] == base:
        if not desktop:
            remember(path, signature, base, remote["desktop"])
        return None
    package = prepare(col, config, cache, path)
    source = native_package(col, cache, signature)
    return (
        "upload",
        package,
        source,
        signature,
        base,
        remote.get("desktop_base", remote["desktop"]),
    )


def publish(plan, config, path):
    _, rendered, source, signature, revision, previous_desktop = plan
    if rendered:
        _, file, sha = rendered
        if sha != revision:
            request(
                config,
                "/v1/package",
                file,
                {
                    "If-Match": revision,
                    "X-Package-SHA256": sha,
                    "X-Desktop-Base": previous_desktop,
                },
            )
        revision = sha
        # Record the compare-and-swap base before sending the larger desktop copy.
        with closing(sqlite3.connect(path)) as db, db:
            put_meta(db, "server_revision", revision)
    source_sha = file_hash(source)
    request(
        config,
        "/v1/desktop",
        source,
        {
            "If-Match": revision,
            "X-Package-SHA256": source_sha,
            "X-Desktop-Base": previous_desktop,
        },
    )
    remember(path, signature, revision, source_sha)
    for old in source.parent.iterdir():
        if old.suffix in (".gz", ".colpkg") and old.is_file():
            old.unlink(missing_ok=True)


def recover(profile: Path) -> None:
    marker = profile / "donkie-cache" / "restore.json"
    if not marker.is_file():
        return
    journal = json.loads(marker.read_text())
    backup = marker.parent / journal["backup"]
    if (
        backup.parent != marker.parent
        or not backup.name.startswith("before-cloud-")
        or not backup.is_dir()
    ):
        raise ValueError("The local donkie restore backup is missing.")
    for name in ("collection.anki2", "collection.media", "collection.media.db2"):
        original = backup / name
        target = profile / name
        if original.exists() or name not in journal["original"]:
            if target.exists():
                target.rename(backup / ("unused-" + name))
            if original.exists():
                original.rename(target)
    remember(
        profile / "collection.practice.sqlite",
        journal["signature"],
        journal["revision"],
        journal.get("desktop", ""),
        journal.get("native_seq", 0),
    )
    marker.unlink()


def install(col, staging, path, original_signature, revision, desktop="", native_seq=0):
    if catalog_signature(col) != original_signature:
        raise ValueError(
            "Cards changed while downloading. Your local edits are saved. Sync again."
        )
    profile = Path(col.path).parent
    files = ("collection.anki2", "collection.media", "collection.media.db2")
    backup = Path(tempfile.mkdtemp(prefix="before-cloud-", dir=staging.parent))
    marker = backup.parent / "restore.json"
    if marker.exists():
        raise ValueError(
            "Reopen the Mac profile to finish recovering the previous download."
        )
    col.close()
    try:
        journal = dict(
            backup=backup.name,
            original=[name for name in files if (profile / name).exists()],
            signature=local_meta(path, "signature"),
            revision=local_meta(path, "server_revision"),
            desktop=local_meta(path, "server_desktop"),
            native_seq=int(local_meta(path, "native_seq") or 0),
        )
        with tempfile.NamedTemporaryFile(
            dir=backup.parent, mode="w", delete=False
        ) as tmp:
            json.dump(journal, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, marker)
        for name in files:
            target = profile / name
            if target.exists():
                target.rename(backup / name)
            staged = staging / name
            if staged.exists():
                staged.rename(target)
        col.reopen()
        col._load_scheduler()
        remember(path, catalog_signature(col), revision, desktop, native_seq)
        marker.unlink()
    except BaseException:
        col.close()
        recover(profile)
        col.reopen()
        col._load_scheduler()
        raise
    # Keep one complete prior version for the user after a successful replacement.
    for other in backup.parent.glob("before-cloud-*"):
        if other != backup and other.is_dir():
            shutil.rmtree(other)
