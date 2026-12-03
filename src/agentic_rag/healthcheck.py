"""Read-only probes. No schema, index, container, or application data mutations."""

from dataclasses import dataclass
import base64
import json
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener

from .config import Settings


@dataclass(frozen=True)
class CheckResult:
    service: str
    status: str
    detail: str


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_opensearch(settings: Settings) -> CheckResult:
    parsed = urlsplit(settings.opensearch_url)
    request = Request(urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1],
                                 parsed.path + "/_cluster/health", "", "")))
    if parsed.username is not None:
        auth = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
        request.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    try:
        # Do not send local service requests through ambient proxies or redirects.
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=settings.healthcheck_timeout) as response:
            payload = json.loads(response.read(65536))
        status = payload.get("status") if isinstance(payload, dict) else None
        if status not in {"green", "yellow", "red"}:
            return CheckResult("OpenSearch", "UNREACHABLE", "Unexpected cluster-health response")
        return CheckResult("OpenSearch", "OK", f"Cluster reachable; health={status}")
    except HTTPError as exc:
        return CheckResult("OpenSearch", "UNREACHABLE", f"HTTP {exc.code}; check authentication and endpoint")
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            detail = "Connection timed out"
        elif isinstance(reason, ConnectionRefusedError):
            detail = "Connection refused"
        elif isinstance(reason, ValueError):
            detail = "Invalid JSON response"
        else:
            detail = "Connection failed; check service, DNS and TLS"
        return CheckResult("OpenSearch", "UNREACHABLE", detail + " (details hidden)")
