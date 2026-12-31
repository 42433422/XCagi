"""Read only the official public download pointer, never a local release cache.

Identity mirrors the formal release verifier (scripts/release/verify_formal_release_identity.py).
The legacy public /xcagi-v<version> path and exact immutable SHA path are the only supported layouts.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

SITE = "https://xiu-ci.com"
DOWNLOAD = SITE + "/download"
POINTER = SITE + "/download-release.json"
_VERSION = re.compile(r"\d+\.\d+\.\d+\.\d+")
_SHA = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LIMIT = 65536


def _json(client: httpx.Client, url: str, deadline: float) -> dict[str, Any]:
    if time.monotonic() >= deadline:
        raise ValueError("public_release_deadline")
    with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
        if response.status_code != 200:
            raise ValueError("public_release_unavailable")
        parts = bytearray()
        for chunk in response.iter_bytes():
            if time.monotonic() >= deadline or len(parts) + len(chunk) > _LIMIT:
                raise ValueError("public_release_response_limit")
            parts.extend(chunk)
    data = json.loads(parts)
    if not isinstance(data, dict):
        raise ValueError("public_release_schema")
    return data


def _read_verified(client: httpx.Client) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    pointer = _json(client, POINTER, deadline)
    version, sha = pointer.get("download_version"), pointer.get("git_sha")
    if (
        not isinstance(version, str)
        or not _VERSION.fullmatch(version)
        or not isinstance(sha, str)
        or not _SHA.fullmatch(sha)
    ):
        raise ValueError("public_release_identity")
    release_id = f"xcagi-{version}-{sha}"
    if (
        pointer.get("schema"),
        pointer.get("version_lock"),
        pointer.get("release_id"),
        pointer.get("release_ready"),
    ) != ("xcagi.download_release.public/v1", version, release_id, True) or pointer.get(
        "release_ready"
    ) is not True:
        raise ValueError("public_release_pointer")
    url = pointer.get("manifest_url")
    valid = [
        f"{SITE}/xcagi-v{version}/manifest.json",
        f"{SITE}/releases/builds/{version}/{sha}/manifest.json",
    ]
    if url not in valid:
        raise ValueError("public_release_manifest_origin")
    manifest = _json(client, url, deadline)
    if (
        manifest.get("schema"),
        manifest.get("version"),
        manifest.get("git_sha"),
        manifest.get("release_id"),
    ) != ("xcagi.download_manifest/v1", version, sha, release_id) or manifest.get(
        "release_ready"
    ) is not True:
        raise ValueError("public_release_manifest_identity")
    enterprise = manifest["channels"]["official_download"]["enterprise"]
    mac = enterprise["mac"]
    if not isinstance(mac, list) or len(mac) != 2:
        raise ValueError("public_release_mac_set")
    rows = [enterprise["win"], *mac]
    names = {
        f"XCAGI-Enterprise-Setup-{version}-x64.exe": "windows_x64",
        f"XCAGI-Enterprise-{version}-mac-arm64.dmg": "mac_arm64",
        f"XCAGI-Enterprise-{version}-mac-x64.dmg": "mac_x64",
    }
    artifacts: dict[str, Any] = {}
    base = url.rsplit("/", 1)[0]
    for row in rows:
        name, size, digest = row.get("filename"), row.get("size"), row.get("sha256")
        if (
            name not in names
            or names[name] in artifacts
            or type(size) is not int
            or size < 1
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
        ):
            raise ValueError("public_release_installer_identity")
        artifact_url = f"{base}/enterprise/{name}"
        if row.get("url") != artifact_url or time.monotonic() >= deadline:
            raise ValueError("public_release_installer_origin")
        response = client.head(artifact_url)
        if response.status_code != 200 or (
            response.headers.get("content-length")
            and response.headers.get("content-length") != str(size)
        ):
            raise ValueError("public_release_installer_unavailable")
        artifacts[names[name]] = {
            "url": artifact_url,
            "size": size,
            "sha256": digest,
            "filename": name,
        }
    if set(artifacts) != set(names.values()):
        raise ValueError("public_release_installer_set")
    return {
        "status": "verified_public_download_manifest",
        "version": version,
        "git_sha": sha,
        "manifest_url": url,
        "release_id": release_id,
        "installers": artifacts,
        "download_page": DOWNLOAD,
    }


def read_public_release() -> dict[str, Any]:
    try:
        with httpx.Client(
            follow_redirects=False, timeout=httpx.Timeout(2.0), trust_env=False
        ) as client:
            return _read_verified(client)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "public_download_unverified", "download_page": DOWNLOAD}


def valid_release_projection(row: Any) -> bool:
    """Validate only the immutable identity of a host-read public projection."""
    if not isinstance(row, dict):
        return False
    if row == {"status": "public_download_unverified", "download_page": DOWNLOAD}:
        return True
    if (
        row.get("status") != "verified_public_download_manifest"
        or row.get("download_page") != DOWNLOAD
    ):
        return False
    version, sha = row.get("version"), row.get("git_sha")
    if (
        not isinstance(version, str)
        or not _VERSION.fullmatch(version)
        or not isinstance(sha, str)
        or not _SHA.fullmatch(sha)
    ):
        return False
    if row.get("release_id") != f"xcagi-{version}-{sha}" or row.get("manifest_url") not in {
        f"{SITE}/xcagi-v{version}/manifest.json",
        f"{SITE}/releases/builds/{version}/{sha}/manifest.json",
    }:
        return False
    names = {
        "windows_x64": f"XCAGI-Enterprise-Setup-{version}-x64.exe",
        "mac_arm64": f"XCAGI-Enterprise-{version}-mac-arm64.dmg",
        "mac_x64": f"XCAGI-Enterprise-{version}-mac-x64.dmg",
    }
    installers = row.get("installers")
    if not isinstance(installers, dict) or set(installers) != set(names):
        return False
    base = row["manifest_url"].rsplit("/", 1)[0]
    for key, name in names.items():
        item = installers[key]
        if (
            not isinstance(item, dict)
            or item.get("filename") != name
            or item.get("url") != f"{base}/enterprise/{name}"
            or type(item.get("size")) is not int
            or item["size"] < 1
            or not isinstance(item.get("sha256"), str)
            or not _SHA256.fullmatch(item["sha256"])
        ):
            return False
    return True
