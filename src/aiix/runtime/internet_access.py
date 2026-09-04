"""Security-bounded internet access and session-local text artifacts."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from uuid import uuid4

from aiix.domain.protocol import utc_now_iso
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolRegistry, ToolResult
from aiix.runtime.runtime_retention import RuntimeArtifactGuard
from aiix.security.secret_store import SecretStore, load_secret_from_environment

INTERNET_RUNTIME_KIND = "internet_access"
INTERNET_TOOL_GROUP = "internet"
BRAVE_SECRET_NAME = "brave_search_api_key"
_BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
_ARTIFACT_ID = re.compile(r"^web_[0-9a-f]{12}$")


@dataclass(frozen=True, slots=True)
class InternetAccessPolicy:
    """Bound network concurrency, time, redirects, and response sizes."""

    enabled: bool = True
    search_provider: str = "brave"
    search_credential_name: str = BRAVE_SECRET_NAME
    max_parallel_requests: int = 8
    max_parallel_requests_per_session: int = 4
    max_parallel_requests_per_origin: int = 2
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 30.0
    max_redirects: int = 5
    max_response_bytes: int = 2 * 1024 * 1024
    max_extracted_bytes: int = 1024 * 1024
    artifact_read_max_bytes: int = 64 * 1024
    search_result_limit: int = 10

    @classmethod
    def from_dict(cls, values: Mapping[str, object] | None) -> "InternetAccessPolicy":
        raw = values or {}
        defaults = cls()

        def integer(name: str, minimum: int = 1) -> int:
            try:
                value = int(raw.get(name, getattr(defaults, name)))
            except (TypeError, ValueError):
                return int(getattr(defaults, name))
            return value if value >= minimum else int(getattr(defaults, name))

        def number(name: str) -> float:
            try:
                value = float(raw.get(name, getattr(defaults, name)))
            except (TypeError, ValueError):
                return float(getattr(defaults, name))
            return value if value > 0 else float(getattr(defaults, name))

        return cls(
            enabled=bool(raw.get("enabled", defaults.enabled)),
            search_provider=str(
                raw.get("search_provider", defaults.search_provider)
            ).strip().lower(),
            search_credential_name=str(
                raw.get(
                    "search_credential_name",
                    defaults.search_credential_name,
                )
            ).strip(),
            max_parallel_requests=integer("max_parallel_requests"),
            max_parallel_requests_per_session=integer(
                "max_parallel_requests_per_session"
            ),
            max_parallel_requests_per_origin=integer(
                "max_parallel_requests_per_origin"
            ),
            connect_timeout_seconds=number("connect_timeout_seconds"),
            read_timeout_seconds=number("read_timeout_seconds"),
            request_timeout_seconds=number("request_timeout_seconds"),
            max_redirects=integer("max_redirects", minimum=0),
            max_response_bytes=integer("max_response_bytes"),
            max_extracted_bytes=integer("max_extracted_bytes"),
            artifact_read_max_bytes=integer("artifact_read_max_bytes"),
            search_result_limit=min(20, integer("search_result_limit")),
        )


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    final_url: str
    headers: Mapping[str, str]
    body: bytes


class InternetAccessError(RuntimeError):
    """Raised for policy, transport, provider, or artifact failures."""


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, pinned_ip: str, port: int, timeout: float) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, pinned_ip: str, port: int, timeout: float) -> None:
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class SafeHttpClient:
    """Fetch public HTTP(S) resources while pinning validated DNS resolutions."""

    def __init__(self, policy: InternetAccessPolicy) -> None:
        self.policy = policy

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        cancellation: object | None = None,
        allow_redirects: bool = True,
        accepted_content_types: tuple[str, ...] = (),
    ) -> HttpResponse:
        current = self._normalize_url(url)
        original_origin = self._origin(current)
        deadline = time.monotonic() + self.policy.request_timeout_seconds
        for redirect_count in range(self.policy.max_redirects + 1):
            self._raise_if_cancelled(cancellation)
            self._remaining(deadline)
            response = self._request_once(
                current,
                headers or {},
                cancellation,
                deadline,
            )
            self._remaining(deadline)
            if response.status not in {301, 302, 303, 307, 308}:
                content_type = response.headers.get("content-type", "").lower()
                if accepted_content_types and not any(
                    content_type.startswith(item) for item in accepted_content_types
                ):
                    raise InternetAccessError(
                        f"Unsupported internet content type: {content_type or 'missing'}"
                    )
                return response
            if not allow_redirects:
                raise InternetAccessError("The provider returned an unexpected redirect.")
            if redirect_count >= self.policy.max_redirects:
                raise InternetAccessError("Internet redirect limit exceeded.")
            location = response.headers.get("location")
            if not location:
                raise InternetAccessError("Internet redirect omitted Location.")
            current = self._normalize_url(urljoin(current, location))
            # Trusted headers such as API credentials must never cross origins.
            if headers and self._origin(current) != original_origin:
                headers = {}
        raise InternetAccessError("Internet redirect limit exceeded.")

    def _request_once(
        self,
        url: str,
        headers: Mapping[str, str],
        cancellation: object | None,
        deadline: float,
    ) -> HttpResponse:
        parsed = urlsplit(url)
        host = str(parsed.hostname or "")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = self._public_addresses(host, port)
        connection: http.client.HTTPConnection | None = None
        last_error: BaseException | None = None
        target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        for address in addresses:
            try:
                connect_timeout = min(
                    self.policy.connect_timeout_seconds,
                    self._remaining(deadline),
                )
                connection = (
                    _PinnedHTTPSConnection(
                        host, address, port, connect_timeout
                    )
                    if parsed.scheme == "https"
                    else _PinnedHTTPConnection(
                        host, address, port, connect_timeout
                    )
                )
                request_headers = {
                    "Accept": "text/html, text/plain, application/xhtml+xml, application/json",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                    "User-Agent": "aiix-internet-runtime/1.0",
                    **dict(headers),
                }
                connection.request("GET", target, headers=request_headers)
                if connection.sock is not None:
                    connection.sock.settimeout(
                        min(
                            self.policy.read_timeout_seconds,
                            self._remaining(deadline),
                        )
                    )
                response = connection.getresponse()
                response_headers = {key.lower(): value for key, value in response.getheaders()}
                encoding = response_headers.get("content-encoding", "identity").lower()
                if encoding not in {"", "identity"}:
                    raise InternetAccessError(
                        f"Encoded internet responses are not accepted: {encoding}"
                    )
                body = bytearray()
                while True:
                    self._raise_if_cancelled(cancellation)
                    if connection.sock is not None:
                        connection.sock.settimeout(
                            min(
                                self.policy.read_timeout_seconds,
                                self._remaining(deadline),
                            )
                        )
                    chunk = response.read(min(65536, self.policy.max_response_bytes + 1))
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > self.policy.max_response_bytes:
                        raise InternetAccessError("Internet response exceeded the byte limit.")
                return HttpResponse(
                    status=int(response.status),
                    final_url=url,
                    headers=response_headers,
                    body=bytes(body),
                )
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                last_error = exc
            finally:
                if connection is not None:
                    connection.close()
        raise InternetAccessError(f"Internet connection failed: {last_error}")

    @staticmethod
    def _normalize_url(url: str) -> str:
        if not isinstance(url, str) or not url.strip():
            raise InternetAccessError("A non-empty URL is required.")
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() not in {"http", "https"}:
            raise InternetAccessError("Only http and https URLs are allowed.")
        if parsed.username is not None or parsed.password is not None:
            raise InternetAccessError("URLs containing credentials are not allowed.")
        host = str(parsed.hostname or "").rstrip(".").lower()
        if not host or host == "localhost" or host.endswith(".localhost"):
            raise InternetAccessError("A public internet hostname is required.")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise InternetAccessError("The URL hostname is invalid.") from exc
        try:
            port = parsed.port
        except ValueError as exc:
            raise InternetAccessError("The URL port is invalid.") from exc
        expected = 443 if parsed.scheme.lower() == "https" else 80
        if port not in {None, expected}:
            raise InternetAccessError("Only standard HTTP and HTTPS ports are allowed.")
        rendered_host = f"[{host}]" if ":" in host else host
        netloc = rendered_host if port is None else f"{rendered_host}:{port}"
        return urlunsplit(
            (parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, "")
        )

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        return (
            parsed.scheme,
            str(parsed.hostname),
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )

    @staticmethod
    def _public_addresses(host: str, port: int) -> tuple[str, ...]:
        try:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise InternetAccessError(f"DNS resolution failed for {host}.") from exc
        addresses = tuple(dict.fromkeys(str(record[4][0]) for record in records))
        if not addresses:
            raise InternetAccessError(f"DNS returned no address for {host}.")
        for value in addresses:
            try:
                address = ipaddress.ip_address(value)
            except ValueError as exc:
                raise InternetAccessError("DNS returned an invalid address.") from exc
            if (
                not address.is_global
                or address.is_loopback
                or address.is_link_local
                or address.is_multicast
                or address.is_private
                or address.is_reserved
                or address.is_unspecified
            ):
                raise InternetAccessError(
                    f"Internet access to non-public address {address} is blocked."
                )
        return addresses

    @staticmethod
    def _raise_if_cancelled(cancellation: object | None) -> None:
        check = getattr(cancellation, "is_cancelled", None)
        if callable(check) and check():
            raise InternetAccessError("Internet request was cancelled.")

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InternetAccessError(
                "Website request exceeded the "
                f"{self.policy.request_timeout_seconds:g}-second timeout."
            )
        return remaining


class _TextExtractor(HTMLParser):
    _HIDDEN = {"script", "style", "noscript", "template", "svg"}
    _BREAKS = {"article", "br", "div", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "li", "main", "p", "section", "table", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._hidden_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        _ = attrs
        if tag.lower() in self._HIDDEN:
            self._hidden_depth += 1
        elif not self._hidden_depth and tag.lower() in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._HIDDEN and self._hidden_depth:
            self._hidden_depth -= 1
        elif not self._hidden_depth and tag.lower() in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.parts.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line).strip()


class InternetArtifactStore:
    """Persist and read only manifest-authorized internet text artifacts."""

    def __init__(
        self,
        artifact_root_for_session: Callable[[str | None], Path],
        policy: InternetAccessPolicy,
        artifact_guard: RuntimeArtifactGuard | None = None,
    ) -> None:
        self._artifact_root_for_session = artifact_root_for_session
        self._policy = policy
        self._artifact_guard = artifact_guard or RuntimeArtifactGuard()

    def write_fetch(
        self,
        *,
        session_id: str,
        source_url: str,
        final_url: str,
        content_type: str,
        text: str,
    ) -> dict[str, object]:
        encoded = text.encode("utf-8")[: self._policy.max_extracted_bytes]
        text = encoded.decode("utf-8", errors="ignore")
        encoded = text.encode("utf-8")
        artifact_id = f"web_{uuid4().hex[:12]}"
        root = self._artifact_root_for_session(session_id)
        root.mkdir(parents=True, exist_ok=True)
        root = root.resolve()
        path = (root / artifact_id).resolve()
        if path.parent != root:
            raise InternetAccessError("Internet artifact path escaped session temp.")
        self._artifact_guard.activate(path)
        try:
            path.mkdir(parents=True, exist_ok=False)
            content_path = path / "content.txt"
            content_path.write_text(text, encoding="utf-8", newline="\n")
            timestamp = utc_now_iso()
            manifest = {
                "schema_version": 1,
                "kind": "internet_fetch",
                "artifact_id": artifact_id,
                "session_id": session_id,
                "status": "inactive",
                "source_url": source_url,
                "final_url": final_url,
                "content_type": content_type,
                "content_file": "content.txt",
                "content_bytes": len(encoded),
                "sha256": hashlib.sha256(encoded).hexdigest(),
                "trust": "untrusted_internet_content",
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            self._write_json(path / "manifest.json", manifest)
        finally:
            self._artifact_guard.deactivate(path)
        return {**manifest, "path": str(content_path)}

    def read(
        self,
        session_id: str,
        artifact_id: str,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, object]:
        if not _ARTIFACT_ID.fullmatch(artifact_id):
            raise InternetAccessError("Invalid internet artifact id.")
        if not session_id:
            raise InternetAccessError("artifact_read requires a session owner.")
        root = self._artifact_root_for_session(session_id).resolve()
        path = (root / artifact_id).resolve()
        if path.parent != root or path.is_symlink():
            raise InternetAccessError("Internet artifact escaped session temp.")
        self._artifact_guard.activate(path)
        try:
            manifest_path = path / "manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise InternetAccessError("Internet artifact manifest is unavailable.") from exc
            if (
                not isinstance(manifest, dict)
                or manifest.get("kind") != "internet_fetch"
                or manifest.get("session_id") != session_id
                or manifest.get("artifact_id") != artifact_id
                or manifest.get("content_file") != "content.txt"
            ):
                raise InternetAccessError("Internet artifact manifest is invalid.")
            content_path = (path / "content.txt").resolve()
            if content_path.parent != path or content_path.is_symlink():
                raise InternetAccessError("Internet artifact content path is invalid.")
            safe_offset = max(0, int(offset))
            safe_limit = max(1, min(int(limit), self._policy.artifact_read_max_bytes))
            try:
                with content_path.open("rb") as handle:
                    handle.seek(safe_offset)
                    content = handle.read(safe_limit)
                    next_byte = handle.read(1)
            except OSError as exc:
                raise InternetAccessError("Internet artifact content is unavailable.") from exc
        finally:
            self._artifact_guard.deactivate(path)
        return {
            "artifact_id": artifact_id,
            "path": str(content_path),
            "offset": safe_offset,
            "bytes_read": len(content),
            "next_offset": safe_offset + len(content),
            "eof": not next_byte,
            "content": content.decode("utf-8", errors="replace"),
            "trust": "untrusted_internet_content",
        }

    @staticmethod
    def _write_json(path: Path, payload: Mapping[str, object]) -> None:
        temporary = path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)


class InternetAccessService:
    """Execute the three quarantined internet tools."""

    def __init__(
        self,
        artifact_root_for_session: Callable[[str | None], Path],
        secret_store: SecretStore,
        policy: InternetAccessPolicy,
        artifact_guard: RuntimeArtifactGuard | None = None,
    ) -> None:
        self.policy = policy
        self._secret_store = secret_store
        self._http = SafeHttpClient(policy)
        self._artifacts = InternetArtifactStore(
            artifact_root_for_session,
            policy,
            artifact_guard,
        )

    def web_search(self, payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            return self._failure("web_search", "A non-empty query is required.")
        if len(query) > 400 or len(query.split()) > 50:
            return self._failure("web_search", "Search query exceeds provider limits.")
        if self.policy.search_provider != "brave":
            return self._failure(
                "web_search",
                f"Unsupported search provider: {self.policy.search_provider}",
            )
        credential_name = self.policy.search_credential_name or BRAVE_SECRET_NAME
        load_secret_from_environment(self._secret_store, credential_name)
        key = self._secret_store.get_secret(credential_name)
        if not key:
            return self._failure(
                "web_search",
                f"Brave Search requires the '{credential_name}' secret or BRAVE_SEARCH_API_KEY.",
            )
        count = max(1, min(int(payload.get("count", self.policy.search_result_limit)), 20))
        parameters = {
            "q": query.strip(),
            "count": count,
            "safesearch": "strict",
        }
        try:
            response = self._http.get(
                f"{_BRAVE_ENDPOINT}?{urlencode(parameters)}",
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": key,
                },
                cancellation=context.cancellation,
                allow_redirects=False,
                accepted_content_types=("application/json",),
            )
            if response.status != 200:
                raise InternetAccessError(f"Search provider returned HTTP {response.status}.")
            decoded = json.loads(response.body.decode("utf-8"))
            web = decoded.get("web", {}) if isinstance(decoded, dict) else {}
            rows = web.get("results", []) if isinstance(web, dict) else []
            results = []
            for item in rows[:count] if isinstance(rows, list) else []:
                if not isinstance(item, dict):
                    continue
                results.append(
                    {
                        "title": str(item.get("title") or ""),
                        "url": str(item.get("url") or ""),
                        "description": str(item.get("description") or ""),
                        "trust": "untrusted_internet_content",
                    }
                )
            return ToolResult(
                tool_name="web_search",
                success=True,
                output={"query": query.strip(), "results": results, "provider": "brave"},
            )
        except (InternetAccessError, json.JSONDecodeError, UnicodeError, ValueError) as exc:
            return self._failure("web_search", str(exc))

    def web_fetch(self, payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        url = payload.get("url")
        session_id = str(context.session_id or "")
        if not isinstance(url, str) or not url.strip():
            return self._failure("web_fetch", "A non-empty URL is required.")
        if not session_id:
            return self._failure("web_fetch", "web_fetch requires a session owner.")
        try:
            response = self._http.get(
                url,
                cancellation=context.cancellation,
                accepted_content_types=("text/html", "text/plain", "application/xhtml+xml"),
            )
            if not 200 <= response.status < 300:
                raise InternetAccessError(f"Fetch returned HTTP {response.status}.")
            content_type = response.headers.get("content-type", "text/plain")
            charset = "utf-8"
            for part in content_type.split(";")[1:]:
                if part.strip().lower().startswith("charset="):
                    charset = part.split("=", 1)[1].strip().strip('"')
            decoded = response.body.decode(charset, errors="replace")
            if content_type.lower().startswith(("text/html", "application/xhtml+xml")):
                parser = _TextExtractor()
                parser.feed(decoded)
                extracted = parser.text()
            else:
                extracted = decoded.replace("\x00", "").strip()
            if not extracted:
                raise InternetAccessError("Fetch produced no extractable text.")
            artifact = self._artifacts.write_fetch(
                session_id=session_id,
                source_url=url.strip(),
                final_url=response.final_url,
                content_type=content_type,
                text=extracted,
            )
            if self._wants_preview(payload.get("preview")):
                artifact = {
                    **artifact,
                    "preview": self._artifacts.read(
                        session_id,
                        str(artifact["artifact_id"]),
                        offset=0,
                        limit=_PREVIEW_BYTES,
                    ),
                }
            return ToolResult(tool_name="web_fetch", success=True, output=artifact)
        except (InternetAccessError, LookupError, OSError, UnicodeError) as exc:
            return self._failure("web_fetch", str(exc))

    @staticmethod
    def _wants_preview(requested: object) -> bool:
        """Report whether the caller asked for the inline preview.

        Absent means no preview. A quoted `"true"` is honoured because models
        routinely send booleans as strings, and rejecting one would cost a whole
        round trip to learn nothing.
        """

        if isinstance(requested, str):
            return requested.strip().casefold() == "true"
        return requested is True

    def artifact_read(self, payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        artifact_id = payload.get("artifact_id")
        if not isinstance(artifact_id, str):
            return self._failure("artifact_read", "An artifact_id is required.")
        try:
            output = self._artifacts.read(
                str(context.session_id or ""),
                artifact_id,
                offset=int(payload.get("offset", 0)),
                limit=int(payload.get("limit", 32768)),
            )
            return ToolResult(tool_name="artifact_read", success=True, output=output)
        except (InternetAccessError, TypeError, ValueError) as exc:
            return self._failure("artifact_read", str(exc))

    @staticmethod
    def _failure(tool_name: str, message: str) -> ToolResult:
        return ToolResult(tool_name=tool_name, success=False, error=message)


# How much extracted text `preview: true` returns inline. Fixed, not caller-tuned:
# the preview is a sniff that tells the agent whether the page is worth reading,
# not a substitute for artifact_read.
_PREVIEW_BYTES = 500


WEB_SEARCH_DEFINITION = ToolDefinition(
    name="web_search",
    description="Search the public web and return bounded untrusted result metadata.",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "count": {"type": "integer", "minimum": 1, "maximum": 20},
        },
        "required": ["query"],
    },
    concurrency_class="parallel",
    direct_callable=False,
    tool_group=INTERNET_TOOL_GROUP,
    runtime_kind=INTERNET_RUNTIME_KIND,
)

WEB_FETCH_DEFINITION = ToolDefinition(
    name="web_fetch",
    description=(
        "Fetch one public HTTP(S) page through SSRF protections, extract text, and "
        "store it as a session-local untrusted artifact. Set `preview` to true to "
        "also receive the first 500 bytes of that text inline, so a page that is "
        "wrong, empty, or a login wall can be discarded without a second call. The "
        "preview reports `eof`: false means text remains, and artifact_read returns "
        "the rest from `next_offset`."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "preview": {
                "type": "boolean",
                "description": (
                    "Return the first 500 bytes of extracted text inline under "
                    "`preview`. Omit for the artifact reference alone."
                ),
            },
        },
        "required": ["url"],
    },
    concurrency_class="parallel",
    direct_callable=False,
    tool_group=INTERNET_TOOL_GROUP,
    runtime_kind=INTERNET_RUNTIME_KIND,
)

ARTIFACT_READ_DEFINITION = ToolDefinition(
    name="artifact_read",
    description="Read a bounded byte range from a fetched session-local text artifact.",
    input_schema={
        "type": "object",
        "properties": {
            "artifact_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
        },
        "required": ["artifact_id"],
    },
    concurrency_class="parallel",
    direct_callable=False,
    tool_group=INTERNET_TOOL_GROUP,
    runtime_kind=INTERNET_RUNTIME_KIND,
)


def build_internet_tool_registry(service: InternetAccessService) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(WEB_SEARCH_DEFINITION, service.web_search)
    registry.register(WEB_FETCH_DEFINITION, service.web_fetch)
    registry.register(ARTIFACT_READ_DEFINITION, service.artifact_read)
    return registry
