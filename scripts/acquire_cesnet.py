#!/usr/bin/env python3
"""Acquire and verify the exact CESNET-AGG23 source archive specified by the SRS.

Run as the ordinary Ubuntu project user. No extraction, model fitting or sudo.
The validated Zenodo metadata must already exist under data/raw/cesnet/.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath
from datetime import datetime, timezone

RECORD_ID = "8053021"
DOI = "10.5281/zenodo.8053021"
FILE_NAME = "CESNET-AGG23.zip"
SIZE = 130924347
MD5 = "54d10d53c97b007d0e1818518f96c896"
URL = "https://zenodo.org/api/records/8053021/files/CESNET-AGG23.zip/content"


def digest(path: Path, algorithm: str) -> str:
    """Compute a file digest without loading the entire archive into RAM."""
    h = hashlib.new(algorithm, usedforsecurity=False) if algorithm == "md5" else hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def load_metadata(path: Path) -> dict:
    record = json.loads(path.read_text(encoding="utf-8"))
    meta = record["metadata"]
    require(str(record["id"]) == RECORD_ID, "Unexpected Zenodo record.")
    require(record.get("doi", meta.get("doi")) == DOI, "Unexpected DOI.")
    require(meta["title"] == "CESNET-AGG23", "Unexpected title.")
    require(meta["license"]["id"].lower() == "cc-by-4.0", "Unexpected license.")
    version = meta.get("version")
    require(not version or str(version).lower().lstrip("v") == "1", "Unexpected version.")
    matches = [item for item in record["files"] if item["key"] == FILE_NAME]
    require(len(matches) == 1, "Expected exactly one matching archive.")
    item = matches[0]
    require(item["size"] == SIZE and item["checksum"] == "md5:" + MD5, "Published archive size or MD5 mismatch.")
    require(item["links"]["self"] == URL, "Unexpected download URL.")
    return record


def verify_archive(path: Path, expected_size: int, expected_md5: str) -> dict:
    require(path.is_file() and not path.is_symlink(), "Archive is missing or a symlink.")
    require(path.stat().st_size == expected_size, "Downloaded size is incorrect; preserve the partial file.")
    require(digest(path, "md5") == expected_md5, "MD5 mismatch; preserve the suspect file and do not extract it.")
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        require(bool(members), "The archive is empty.")
        names: set[str] = set()
        expanded = 0
        for member in members:
            name = member.filename
            posix_path = PurePosixPath(name)
            require(not posix_path.is_absolute() and ".." not in posix_path.parts and "\\" not in name and ":" not in name, f"Unsafe archive path: {name!r}")
            normalized = str(posix_path)
            require(normalized not in names, f"Duplicate archive path: {name!r}")
            names.add(normalized)
            require((member.external_attr >> 16) & 0o170000 != 0o120000, f"Symlink member: {name!r}")
            expanded += member.file_size
        free = shutil.disk_usage(path.parent).free
        require(expanded <= free, f"Expanded archive size {expanded} exceeds current free space {free}.")
        bad = archive.testzip()
        require(bad is None, f"ZIP CRC check failed: {bad}")
        return {
            "size_bytes": expected_size,
            "md5": expected_md5,
            "sha256": digest(path, "sha256"),
            "member_count": len(members),
            "expanded_bytes": expanded,
            "members": [
                {"path": m.filename, "size_bytes": m.file_size, "compressed_bytes": m.compress_size}
                for m in members
            ],
        }


def acquire(root: Path) -> None:
    data = root / "data" / "raw" / "cesnet"
    data.mkdir(parents=True, exist_ok=True)
    metadata_path = data / "zenodo_record.json"
    record = load_metadata(metadata_path)
    final = data / FILE_NAME
    part = data / (FILE_NAME + ".part")
    manifest = data / "acquisition_manifest.json"
    require(not final.is_symlink() and not part.is_symlink() and not manifest.is_symlink(), "Unexpected symlink.")
    if final.exists():
        print("Existing archive found; verifying, not downloading again.", flush=True)
        info = verify_archive(final, SIZE, MD5)
    else:
        existing = part.stat().st_size if part.exists() else 0
        require(existing <= SIZE, "Partial archive exceeds expected size.")
        if existing < SIZE:
            require(shutil.disk_usage(data).free > SIZE - existing + 64 * 1024**2, "Insufficient available storage.")
            wget = shutil.which("wget")
            if not wget:
                raise RuntimeError("wget not found. Use the verified Ubuntu environment.")
            print("Downloading/resuming the pinned archive via HTTPS.", flush=True)
            subprocess.run([wget, "--https-only", "--timeout=60", "--tries=3",
                            "--continue", "-O", str(part), URL], check=True)
        print("Verifying file length, publisher MD5 and ZIP integrity.", flush=True)
        info = verify_archive(part, SIZE, MD5)
        # Hard link is atomic and never overwrites a pre-existing verified archive.
        os.link(part, final)
        part.unlink()
    provenance = {
        "dataset": "CESNET-AGG23",
        "required_release": "1",
        "record_id": RECORD_ID,
        "doi": DOI,
        "explicit_metadata_version": record["metadata"].get("version"),
        "license": "CC BY 4.0",
        "source_url": URL,
        "metadata_sha256": digest(metadata_path, "sha256"),
        "archive": FILE_NAME,
        "source_record": "zenodo_record.json",
        "scope": "Full publisher archive acquired; selected aggregate CSV and actual time coverage still pending schema inspection.",
        "archive_verified_utc": datetime.now(timezone.utc).isoformat(),
        **info,
    }
    if manifest.exists():
        saved = json.loads(manifest.read_text(encoding="utf-8"))
        comparable = dict(provenance)
        comparable.pop("archive_verified_utc")
        saved_comparable = dict(saved)
        saved_comparable.pop("archive_verified_utc", None)
        require(saved_comparable == comparable, "Existing manifest differs; review without overwriting.")
    else:
        with manifest.open("x", encoding="utf-8") as stream:
            json.dump(provenance, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    print("Archive:", final)
    print("Size:", info["size_bytes"])
    print("MD5:", info["md5"])
    print("SHA256:", info["sha256"])
    print("Members:", info["member_count"])
    print("Expanded bytes:", info["expanded_bytes"])
    for item in info["members"][:30]:
        print(f"MEMBER {item['size_bytes']:>12}  {item['path']}")
    if info["member_count"] > 30:
        print("Additional members are listed in the manifest.")
    print("Manifest:", manifest)
    print("CESNET_ARCHIVE_VERIFIED")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    try:
        acquire(root)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError,
            subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(f"ACQUISITION_FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
