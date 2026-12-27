"""A small built frontend."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

_SCRIPT = b"export const ready=true;"


def _write_bundle(root: Path, *, encoded: bool = False) -> None:
    assets = root / "assets"
    assets.mkdir()
    values = {
        "index.html": b"<!doctype html><html><body><div id=app></div></body></html>",
        "assets/index-deadbeef.js": _SCRIPT,
        "assets/index-deadbeef.css": b":root{color-scheme:light}",
    }
    if encoded:
        # The loader treats sibling bytes as opaque, so a marked payload stands
        # in for Brotli output that the standard library cannot produce.
        values["assets/index-deadbeef.js.br"] = b"brotli:" + _SCRIPT
        values["assets/index-deadbeef.js.gz"] = gzip.compress(_SCRIPT, mtime=0)
    records = []
    for path, payload in values.items():
        destination = root.joinpath(*path.split("/"))
        destination.write_bytes(payload)
        records.append(
            {
                "kind": (
                    "shell"
                    if path == "index.html"
                    else "br"
                    if path.endswith(".br")
                    else "gzip"
                    if path.endswith(".gz")
                    else "style"
                    if path.endswith(".css")
                    else "script"
                ),
                "path": path,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
            }
        )
    records.sort(key=lambda record: record["path"])
    identity_input = json.dumps(
        {
            "schema": "review-react-assets-v1",
            "entry": "index.html",
            "assets": records,
        },
        separators=(",", ":"),
    ).encode()
    manifest = {
        "schema": "review-react-assets-v1",
        "build_identity": hashlib.sha256(identity_input).hexdigest(),
        "entry": "index.html",
        "assets": records,
    }
    (root / "review-assets-v1.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
