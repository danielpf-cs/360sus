"""Private content-addressed Bronze snapshots and immutable run receipts."""
from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from .connectors.base import BaseConnector, ConnectorError, Download

def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()

def safe_component(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", value):
        raise ConnectorError("INVALID_PARTITION_KEY")
    return value

def immutable_write(path: Path, data: bytes) -> bool:
    """Return True if created; existing identical bytes are a safe no-op."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        temporary = Path(tmp.name)
    try:
        try:
            os.link(temporary, path)
            return True
        except FileExistsError:
            if path.read_bytes() != data:
                raise ConnectorError("IMMUTABILITY_CONFLICT")
            return False
    finally:
        temporary.unlink(missing_ok=True)

class BronzeStore:
    def __init__(self, root: Path):
        self.root = root

    def save(self, download: Download) -> dict:
        r = download.resource
        sha = digest(download.body)
        relative = Path(safe_component(r.source_id), safe_component(r.partition), sha)
        folder = self.root / "snapshots" / relative
        payload_name = {"json": "payload.json", "zip": "payload.zip"}.get(download.payload_format)
        if payload_name is None:
            raise ConnectorError("UNSUPPORTED_PAYLOAD_FORMAT")
        immutable_write(folder / payload_name, download.body)
        # Capture-time headers go in run receipts, not in the deterministic
        # content manifest. A later collection can have the same content.
        manifest = {"schema_version": "bronze-v1", "source_id": r.source_id,
                    "partition": r.partition, "url": r.url, "sha256": sha,
                    "bytes": len(download.body), "payload": payload_name,
                    "publication_status": "not_approved"}
        created = immutable_write(folder / "manifest.json", json_bytes(manifest))
        return {"source_id": r.source_id, "partition": r.partition, "url": r.url,
                "sha256": sha, "bytes": len(download.body), "http_status": download.http_status,
                "etag": download.etag, "last_modified": download.last_modified,
                "content_type": download.content_type,
                "record_count": download.record_count, "data_status": download.data_status,
                "validation_details": download.validation_details,
                "outcome": "new_snapshot" if created else "known_content",
                "snapshot": str(relative)}

    def collect(self, connector: BaseConnector) -> dict:
        """Record partial failures without rewriting any snapshot.

        Same bytes are saved once; every run has an independent receipt.
        known_content does not imply this is the most recent source revision.
        """
        started_at = datetime.now(timezone.utc).isoformat()
        run_id = str(uuid4())
        entries = []
        for resource in connector.discover():
            fetched_at = datetime.now(timezone.utc).isoformat()
            try:
                download = connector.fetch(resource)
                if download.resource != resource:
                    raise ConnectorError("RESOURCE_MISMATCH")
                record = self.save(download)
            except (ConnectorError, OSError) as exc:
                record = {"source_id": resource.source_id, "partition": resource.partition,
                          "url": resource.url, "outcome": "failed",
                          "error_code": str(exc) if isinstance(exc, ConnectorError) else "STORAGE_ERROR"}
            record["requested_at"] = fetched_at
            record["completed_at"] = datetime.now(timezone.utc).isoformat()
            entries.append(record)
        receipt = {"run_id": run_id, "started_at": started_at,
                   "completed_at": datetime.now(timezone.utc).isoformat(), "resources": entries,
                   "success": bool(entries) and all(e["outcome"] != "failed" for e in entries),
                   "publication_status": "not_approved"}
        immutable_write(self.root / "runs" / f"{run_id}.json", json_bytes(receipt))
        return receipt
