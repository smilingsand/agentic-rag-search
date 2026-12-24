"""Central configuration. Loading settings performs no service or file writes."""

from dataclasses import dataclass, field
import errno
import os
from pathlib import Path
import stat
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


def lstat_or_none(path):
    """One lstat, without following links; None when nothing exists there."""
    try:
        return os.lstat(path)
    except ValueError:
        return None
    except OSError as exc:  # the same conditions Path.exists() treats as missing
        if (exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
                or getattr(exc, 'winerror', None) in (21, 123, 1921)):
            return None
        raise


_resolved_roots = {}


def checked_local_path(root: Path, candidate: Path, within: Path | None = None) -> Path:
    """Reject escapes and existing links before using a project-local path.

    ``within`` additionally confines the candidate to a directory below root.
    Every component down from root is checked for links, so that needs no
    second walk.
    """
    root = root.absolute()
    candidate = candidate if candidate.is_absolute() else root / candidate
    if '..' in candidate.parts or not candidate.is_relative_to(root):
        raise ConfigurationError('Project path must remain inside the project root')
    if within is not None and not (candidate.is_relative_to(within) and within.is_relative_to(root)):
        raise ConfigurationError('Project path must remain inside its data root')
    parts = [str(root)]
    for name in candidate.relative_to(root).parts:
        parts.append(os.path.join(parts[-1], name))
    # A concurrent mkdir can change Windows' non-strict resolution of missing
    # components. Retry only if a previously missing component became present;
    # repeat every link, reparse and resolved-containment check from the start.
    for attempt in range(2):
        missing = []
        for part in parts:
            info = lstat_or_none(part)
            if info is None:
                missing.append(part)
            elif (stat.S_ISLNK(info.st_mode)
                    or getattr(info, 'st_reparse_tag', 0) == getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', -1)):
                raise ConfigurationError('Project path cannot contain links')
            elif getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ConfigurationError('Project path cannot contain reparse points')
        # A remembered root can only make this comparison stricter: if an
        # ancestor was redirected since, the candidate now resolves elsewhere.
        resolved_root = _resolved_roots.get(parts[0]) or root.resolve()
        if candidate.resolve().is_relative_to(resolved_root):
            if parts[0] not in missing:
                _resolved_roots[parts[0]] = resolved_root
            return candidate
        if attempt == 0 and any(lstat_or_none(part) is not None for part in missing):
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
