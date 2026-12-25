"""Bounded HTTP GET client with explicit retry and redirect policy."""
from collections.abc import Callable
import http.client
import time
import urllib.error
import urllib.parse
import urllib.request

from .base import ConnectorError, Download, Resource

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class HttpClient:
    def __init__(self, allowed_hosts: set[str], *, timeout: float = 10,
                 attempts: int = 3, max_bytes: int = 8 * 1024 * 1024,
                 accepted_media_types: frozenset[str] = frozenset({"application/json"}),
                 opener=None, sleep: Callable[[float], None] = time.sleep):
        if not allowed_hosts or not accepted_media_types or timeout <= 0 or not 1 <= attempts <= 5 or max_bytes <= 0:
            raise ValueError("invalid HTTP settings")
        self.allowed_hosts = frozenset(allowed_hosts)
        self.accepted_media_types = frozenset(accepted_media_types)
        self.timeout, self.attempts, self.max_bytes = timeout, attempts, max_bytes
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.sleep = sleep

    def get(self, resource: Resource) -> Download:
        try:
            parsed = urllib.parse.urlsplit(resource.url)
            port = parsed.port
        except ValueError:
            raise ConnectorError("URL_POLICY") from None
        if (parsed.scheme != "https" or parsed.hostname not in self.allowed_hosts
                or parsed.username or parsed.password or port not in (None, 443)
                or parsed.fragment):
            raise ConnectorError("URL_POLICY")
        req = urllib.request.Request(resource.url, headers={
            "Accept": ", ".join(sorted(self.accepted_media_types)), "Accept-Encoding": "identity",
            "User-Agent": "360SUS-local-pilot/0.1",
        })
        last_code = "NETWORK_ERROR"
        for attempt in range(self.attempts):
            delay = min(2 ** attempt, 8)
            try:
                with self.opener.open(req, timeout=self.timeout) as response:
                    if response.geturl() != resource.url:
                        raise ConnectorError("UNEXPECTED_REDIRECT")
                    if response.status != 200:
                        raise ConnectorError("UNEXPECTED_HTTP_STATUS")
                    content_type = response.headers.get("Content-Type", "")
                    if content_type.split(";", 1)[0].strip().lower() not in self.accepted_media_types:
                        raise ConnectorError("UNEXPECTED_CONTENT_TYPE")
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise ConnectorError("UNEXPECTED_ENCODING")
                    length = response.headers.get("Content-Length")
                    expected = None
                    if length is not None:
                        if not length.isascii() or not length.isdecimal() or len(length) > 12:
                            raise ConnectorError("INVALID_CONTENT_LENGTH")
                        expected = int(length)
                        if expected > self.max_bytes:
                            raise ConnectorError("RESPONSE_TOO_LARGE")
                    body = response.read(self.max_bytes + 1)
                    if len(body) > self.max_bytes:
                        raise ConnectorError("RESPONSE_TOO_LARGE")
                    if expected is not None and len(body) != expected:
                        last_code = "INCOMPLETE_RESPONSE"
                    else:
                        return Download(resource, body, response.status, content_type,
                                        response.headers.get("ETag"), response.headers.get("Last-Modified"))
            except urllib.error.HTTPError as exc:
                try:
                    last_code = f"HTTP_{exc.code}"
                    if exc.code not in (408, 429, 500, 502, 503, 504):
                        raise ConnectorError(last_code) from None
                    retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6:
                        if int(retry_after) > 30:
                            raise ConnectorError("RETRY_AFTER_TOO_LONG") from None
                        delay = max(delay, int(retry_after))
                finally:
                    exc.close()
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    http.client.IncompleteRead, http.client.RemoteDisconnected):
                last_code = "NETWORK_ERROR"
            if attempt + 1 < self.attempts:
                self.sleep(delay)
        raise ConnectorError(last_code)
