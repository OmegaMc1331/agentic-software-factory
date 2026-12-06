"""Verify release dashboard assets against the independently reviewed reference."""

import re
import subprocess

from ci_privacy import (
    JSON_LIMIT, MEMBER_LIMIT, OID, SHA256, PrivacyError,
    bounded_read, digest, directory, encode, parse, screen,
)


REFERENCE = "scripts/v2_p14/frontend-assets.json"
INPUTS = (".gitattributes", ".node-version", "apps/dashboard")
ASSET_COUNT = 106
FONT = re.compile(r"assets/((?:inter|jetbrains-mono)-latin-wght-normal)-[a-zA-Z0-9_-]+\.woff2")
WEB_ASSET = re.compile(r"assets/[a-zA-Z0-9_.-]+\.(?:js|css)")
WEB_FILES = {"index.html", "projects.html", "workspace.html", "licenses/inter-OFL.txt", "licenses/jetbrains-mono-OFL.txt"}


def git(root, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], cwd=root, stderr=subprocess.DEVNULL, timeout=15
    )


def input_objects(root, source):
    objects = {}
    for row in git(root, "ls-tree", "-z", "--full-tree", source, "--", *INPUTS).split(b"\0"):
        if row:
            identity, path = row.decode("ascii").split("\t")
            _, kind, oid = identity.split()
            if not OID.fullmatch(oid) or kind != ("tree" if path == "apps/dashboard" else "blob"):
                raise PrivacyError("Unexpected frontend input identity")
            objects[path] = oid
    if set(objects) != set(INPUTS):
        raise PrivacyError("Incomplete frontend input identity")
    return objects


def asset_type(path):
    if FONT.fullmatch(path):
        return "font"
    if path in WEB_FILES or WEB_ASSET.fullmatch(path):
        return "text"
    raise PrivacyError("Unexpected embedded asset type")


def reference(root, source):
    if not OID.fullmatch(source) or git(root, "rev-parse", "HEAD").decode("ascii").strip() != source:
        raise PrivacyError("Asset reference checkout source mismatch")
    committed = git(root, "show", f"{source}:{REFERENCE}")
    if len(committed) > JSON_LIMIT or bounded_read(root / REFERENCE, JSON_LIMIT).replace(b"\r\n", b"\n") != committed:
        raise PrivacyError("Asset reference differs from committed bytes")
    record = parse(committed)
    if (set(record) != {"schemaVersion", "frontendInputObjects", "assets"} or record["schemaVersion"] != 1
            or record["frontendInputObjects"] != input_objects(root, source)):
        raise PrivacyError("Stale frontend asset reference")
    assets = record["assets"]
    if type(assets) is not list or len(assets) != ASSET_COUNT:
        raise PrivacyError("Unexpected frontend reference count")
    paths = []
    for row in assets:
        if (type(row) is not dict or set(row) != {"path", "bytes", "sha256"} or type(row["path"]) is not str
                or type(row["bytes"]) is not int or not 0 <= row["bytes"] <= MEMBER_LIMIT
                or type(row["sha256"]) is not str or not SHA256.fullmatch(row["sha256"])):
            raise PrivacyError("Invalid frontend asset reference row")
        kind = asset_type(row["path"])
        if not row["bytes"] and (kind != "text" or not row["path"].endswith(".js") or row["sha256"] != digest(b"")):
            raise PrivacyError("Unsupported empty frontend asset")
        paths.append(row["path"])
    if paths != sorted(set(paths)) or not WEB_FILES <= set(paths):
        raise PrivacyError("Invalid frontend reference paths")
    return assets


def inspect_assets(root, expected):
    dist = root / "apps/dashboard/dist"
    directory(dist)
    assets = []
    for folder, directories, files in dist.walk(follow_symlinks=False):
        for name in directories:
            directory(folder / name)
        for name in files:
            file = folder / name
            relative = file.relative_to(dist).as_posix()
            data = bounded_read(file)
            if asset_type(relative) == "font":
                font = FONT.fullmatch(relative)
                family = font[1].removesuffix("-latin-wght-normal")
                origin = root / "apps/dashboard/node_modules/@fontsource-variable" / family / "files" / (font[1] + ".woff2")
                if data[:4] != b"wOF2" or data != bounded_read(origin):
                    raise PrivacyError("Unsupported embedded font")
            else:
                screen(data)
            assets.append({"path": relative, "bytes": len(data), "sha256": digest(data)})
    if not {"index.html", "projects.html", "workspace.html"} <= {item["path"] for item in assets}:
        raise PrivacyError("Missing embedded entry points")
    if sorted(assets, key=lambda item: item["path"]) != sorted(expected, key=lambda item: item["path"]):
        raise PrivacyError("Embedded asset inventory mismatch")


def require_manifest(expected, declared):
    if type(declared) is not list or encode(declared) != encode(expected):
        raise PrivacyError("Package or build asset inventory differs from the independent reference")


def verified_inventory(root, source):
    assets = reference(root, source)
    inspect_assets(root, assets)
    return assets
