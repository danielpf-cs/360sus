"""Shared connector boundary: discover resources, fetch validated bytes.

Discovery describes the requested partitions; it does not establish that a
source has published a valid observation or that the data are approved.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass

@dataclass(frozen=True)
class Resource:
    source_id: str
    partition: str
    url: str

@dataclass(frozen=True)
class Download:
    resource: Resource
    body: bytes
    http_status: int
    content_type: str
    etag: str | None = None
    last_modified: str | None = None
    record_count: int | None = None
    data_status: str = "unchecked"
    payload_format: str = "json"
    validation_details: dict[str, str | int] | None = None

class ConnectorError(RuntimeError):
    """Safe, non-content-bearing ingestion failure."""

class BaseConnector(ABC):
    @abstractmethod
    def discover(self) -> tuple[Resource, ...]:
        """Return configured resources without performing network I/O."""

    @abstractmethod
    def fetch(self, resource: Resource) -> Download:
        """Fetch and validate one resource; never publish it."""
