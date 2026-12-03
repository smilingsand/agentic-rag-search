"""Central configuration. Loading settings performs no service or file writes."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


class ConfigurationError(ValueError):
    """A configuration value is invalid; messages must never contain secrets."""


@dataclass(frozen=True)
class Settings:
    project_root: Path
    source_web_dir: Path
    source_pdf_dir: Path
    output_dir: Path
    opensearch_url: str = field(repr=False)
    opensearch_index_prefix: str
    healthcheck_timeout: int
    opensearch_document_index: str = 'arp-dev-tangerine-documents-v1'
    opensearch_expected_node: str = 'rag-opensearch'
    opensearch_expected_cluster_uuid: str = ''
    opensearch_request_timeout: int = 30


def checked_local_path(root: Path, candidate: Path) -> Path:
    """Reject escapes and existing links before using a project-local path."""
    root = root.absolute()
    candidate = candidate if candidate.is_absolute() else root / candidate
    if '..' in candidate.parts or not candidate.is_relative_to(root):
        raise ConfigurationError('Project path must remain inside the project root')
    parts = (root, *(root.joinpath(*candidate.relative_to(root).parts[:i])
                     for i in range(1, len(candidate.relative_to(root).parts) + 1)))
    # A concurrent mkdir can change Windows' non-strict resolution of missing
    # components. Retry only if a previously missing component became present;
    # repeat every link, reparse and resolved-containment check from the start.
    for attempt in range(2):
        missing = []
        for part in parts:
            if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
                raise ConfigurationError('Project path cannot contain links')
            if part.exists():
                if getattr(part.lstat(), 'st_file_attributes', 0) & 0x400:
                    raise ConfigurationError('Project path cannot contain reparse points')
            else:
                missing.append(part)
        if candidate.resolve().is_relative_to(root.resolve()):
            return candidate
        if attempt == 0 and any(part.exists() for part in missing):
            continue
        raise ConfigurationError('Project path must remain inside the project root')
    return candidate


def configuration_root() -> Path:
    """Bootstrap root is process-only; .env cannot redirect its own location."""
    default_root = Path(__file__).resolve().parents[2]
    root_override = os.environ.get("RAG_PROJECT_ROOT", "").strip()
    root = Path(root_override).expanduser() if root_override else default_root
    if not root.is_absolute():
        raise ConfigurationError("RAG_PROJECT_ROOT must be an absolute path")
    return checked_local_path(default_root, root).resolve()


def runtime_environment(*, root: Path | None = None) -> dict:
    """Project .env < process environment, without interpolation or os mutation."""
    root = configuration_root() if root is None else root
    try:
        path = checked_local_path(root, Path('.env'))
        local = dotenv_values(path, encoding='utf-8-sig', interpolate=False)
    except (OSError, ValueError):
        raise ConfigurationError('Local environment configuration is unavailable') from None
    return {**local, **os.environ}


def runtime_value(name: str, default: str = '') -> str:
    value = runtime_environment().get(name)
    return default if value is None else str(value).strip()


def load_settings() -> Settings:
    root = configuration_root()
    values = runtime_environment(root=root)

    def value(name: str, default: str = "") -> str:
        return str(values.get(name) or default).strip()

    def number(name: str, default: int, maximum: int) -> int:
        try:
            result = int(value(name, str(default)))
            if not 1 <= result <= maximum:
                raise ValueError
            return result
        except ValueError:
            raise ConfigurationError(f"{name} must be an integer in 1..{maximum}") from None

    url = value("OPENSEARCH_URL", value("OPENSEARCH_HOST", "http://127.0.0.1:9210"))
    if "://" not in url:
        url = "http://" + url
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError
        parsed.port
    except ValueError:
        raise ConfigurationError("OpenSearch URL must be a valid HTTP(S) URL") from None

    return Settings(
        project_root=root,
        source_web_dir=root / "source-web",
        source_pdf_dir=root / "source-pdf",
        output_dir=checked_local_path(root, Path("output")),
        opensearch_url=url.rstrip("/"),
        opensearch_index_prefix="arp-dev-",
        healthcheck_timeout=number("RAG_HEALTHCHECK_TIMEOUT", 3, 60),
        opensearch_document_index="arp-dev-tangerine-documents-v1",
        opensearch_expected_node="rag-opensearch",
        opensearch_expected_cluster_uuid=value("OPENSEARCH_EXPECTED_CLUSTER_UUID"),
        opensearch_request_timeout=30,
    )
