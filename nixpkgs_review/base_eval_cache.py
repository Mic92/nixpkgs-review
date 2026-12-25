"""Native `branch_rev`-keyed cache for base `list_packages` evaluations.

Opt in only for revisions whose inventory is independent of temporary
worktree paths and other ambient inputs. Dynamic user configuration always
bypasses the cache.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zlib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .buildenv import render_nixpkgs_config
from .utils import ROOT, System, current_system, warn

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator

    from .nix import BuildConfig

# Earlier versions could publish an empty inventory from a marker alone.
CACHE_SCHEMA_VERSION: Final[int] = 4
_CACHE_PREFIX: Final = f"nixpkgs-review-base-v{CACHE_SCHEMA_VERSION}-"
DEFAULT_MAX_ENTRIES: Final[int] = 16
CACHE_FILE_SUFFIX: Final[str] = ".jsonl.gz"
LOCK_FILE_SUFFIX: Final[str] = ".lock"
LIST_PACKAGES_NIX_PATH: Final[Path] = ROOT.joinpath("nix/listPackages.nix")

_FULL_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}$")
_TRUTHY_ENV_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class BaseEvalCacheConfig:
    """Configuration for the base `list_packages` evaluation cache."""

    enabled: bool = False
    cache_dir: Path | None = None
    max_entries: int = DEFAULT_MAX_ENTRIES


@dataclass(frozen=True)
class BaseEvalCacheKeyInputs:
    """Revision and configuration for a local base listing."""

    base_rev: str
    included_pr_revs: list[str]
    systems: set[System]
    build_config: BuildConfig
    extra_nixpkgs_config: str
    check_meta: bool = False
    worktree_dir: Path | None = None


@dataclass(frozen=True)
class BaseEvalCacheKey:
    """Only the digest may leave the key builder. Inputs can contain secrets."""

    digest: str


@dataclass(frozen=True)
class BaseEvalCacheResult:
    """Outcome of a base evaluation lookup/compute."""

    status: str  # "hit" | "miss" | "bypass"
    cache_key: str | None
    packages: dict[System, list[tuple[str, str, str, str | None, str | None]]]


def env_flag_enabled(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def default_max_entries_from_env() -> int:
    raw = os.environ.get("NIXPKGS_REVIEW_BASE_EVAL_CACHE_MAX_ENTRIES")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_ENTRIES
    try:
        value = int(raw.strip())
    except ValueError:
        warn(
            "Invalid NIXPKGS_REVIEW_BASE_EVAL_CACHE_MAX_ENTRIES="
            f"{raw!r}; falling back to {DEFAULT_MAX_ENTRIES}"
        )
        return DEFAULT_MAX_ENTRIES
    return max(0, value)


def base_eval_cache_config_from_args(args: argparse.Namespace) -> BaseEvalCacheConfig:
    """Build BaseEvalCacheConfig from parsed CLI args and environment variables."""
    disabled = bool(getattr(args, "no_base_eval_cache", False)) or env_flag_enabled(
        "NIXPKGS_REVIEW_NO_BASE_EVAL_CACHE"
    )
    raw_dir = getattr(args, "base_eval_cache_dir", None)
    requested = (
        bool(getattr(args, "base_eval_cache", False))
        or raw_dir is not None
        or env_flag_enabled("NIXPKGS_REVIEW_BASE_EVAL_CACHE")
        or bool(os.environ.get("NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR"))
    )
    cache_dir = Path(raw_dir).expanduser().absolute() if raw_dir is not None else None
    raw_max = getattr(args, "base_eval_cache_max_entries", None)
    max_entries = (
        max(0, int(raw_max)) if raw_max is not None else default_max_entries_from_env()
    )
    return BaseEvalCacheConfig(
        enabled=requested and not disabled,
        cache_dir=cache_dir,
        max_entries=max_entries,
    )


def default_base_eval_cache_dir() -> Path | None:
    """Resolve the persistent base-eval cache directory following XDG conventions."""
    if override := os.environ.get("NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR"):
        return Path(override).expanduser().absolute()
    if app_cache_dir := os.environ.get("NIXPKGS_REVIEW_CACHE_DIR"):
        base = Path(app_cache_dir)
    elif xdg_cache_raw := os.environ.get("XDG_CACHE_HOME"):
        base = Path(xdg_cache_raw)
    elif home := os.environ.get("HOME"):
        base = Path(home) / ".cache"
    else:
        return None
    return base.expanduser().absolute() / "nixpkgs-review" / "base-eval-cache"


def is_full_commit_sha(rev: str) -> bool:
    return bool(_FULL_SHA_RE.fullmatch(rev))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@functools.lru_cache(maxsize=16)
def _sha256_file_cached(path_str: str, mtime_ns: int, size: int) -> str:
    # mtime_ns and size are part of the cache key so replaced files invalidate.
    _ = (mtime_ns, size)
    digest = hashlib.sha256()
    with Path(path_str).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    try:
        return _sha256_file_cached(str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


@functools.lru_cache(maxsize=8)
def _probe_version_output(binary_realpath: str, mtime_ns: int, size: int) -> str | None:
    _ = (mtime_ns, size)
    try:
        res = subprocess.run(
            [binary_realpath, "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    output = res.stdout.strip()
    return output or None


def _binary_identity(cmd_name: str) -> dict[str, str | None]:
    resolved = shutil.which(cmd_name)
    if not resolved:
        return {"realpath": None, "version": None, "sha256": None}
    real = os.path.realpath(resolved)
    real_path = Path(real)
    try:
        st = real_path.stat()
    except OSError:
        return {"realpath": real, "version": None, "sha256": None}
    return {
        "realpath": real,
        "version": _probe_version_output(real, st.st_mtime_ns, st.st_size),
        "sha256": _sha256_file_cached(real, st.st_mtime_ns, st.st_size),
    }


@functools.lru_cache(maxsize=1)
def _nixpkgs_review_version() -> str:
    try:
        return metadata.version("nixpkgs_review")
    except metadata.PackageNotFoundError:
        return "0.0.0"


# Accept a small literal subset rather than trying to detect every way a
# Nix expression can import a file or read an environment variable.
_LITERAL_CONFIG = re.compile(
    r"\{\s*(?:[a-zA-Z_][a-zA-Z0-9_-]*\s*=\s*(?:true|false|null|[0-9]+)\s*;\s*)*\}\s*"
)


def _config_digest(inputs: BaseEvalCacheKeyInputs) -> str | None:
    extra = inputs.extra_nixpkgs_config
    if not _LITERAL_CONFIG.fullmatch(extra):
        return None
    config = inputs.build_config.nixpkgs_config
    try:
        if not config.samefile(os.environ["NIXPKGS_CONFIG"]):
            return None
        content = config.read_bytes()
        rendered = render_nixpkgs_config(
            allow_aliases=inputs.build_config.allow.aliases, extra_nixpkgs_config=extra
        )
        if content != rendered.encode() and not _LITERAL_CONFIG.fullmatch(
            content.decode()
        ):
            return None
    except (KeyError, OSError, UnicodeDecodeError):
        return None
    return _sha256_bytes(content)


def _standard_nix_path(inputs: BaseEvalCacheKeyInputs) -> bool:
    """Only normalize Builddir's own worktree and empty overlay directory."""
    config = inputs.build_config
    if any(name in {"nix-path", "extra-nix-path"} for name, _ in config.options):
        return False
    match config.nix_path.split():
        case [root, overlays] if (
            root == f"nixpkgs={inputs.worktree_dir}"
            and overlays.startswith("nixpkgs-overlays=")
        ):
            path = Path(overlays.removeprefix("nixpkgs-overlays="))
            try:
                return (
                    path.is_absolute()
                    and not path.is_symlink()
                    and not any(path.iterdir())
                )
            except OSError:
                return False
        case _:
            return False


def _nix_settings_digest() -> str | None:
    # Read effective settings each time, including nix.conf and its includes.
    # The evaluator explicitly overrides nix-path, checked separately above.
    try:
        result = subprocess.run(
            [
                "nix",
                "--extra-experimental-features",
                "nix-command",
                "--nix-path",
                "",
                "config",
                "show",
                "--json",
            ],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        warn("Could not read effective Nix settings. Skipping base evaluation cache.")
        return None
    return _sha256_bytes(result.stdout)


def _collect_nix_env() -> dict[str, Any]:
    return {
        "NIX_CONFIG": os.environ.get("NIX_CONFIG"),
        "NIX_CONF_DIR": os.environ.get("NIX_CONF_DIR"),
        "NIX_USER_CONF_FILES": os.environ.get("NIX_USER_CONF_FILES"),
        "NIX_STORE_DIR": os.environ.get("NIX_STORE_DIR"),
        "NIX_REMOTE": os.environ.get("NIX_REMOTE"),
        "NIXPKGS_ALLOW": {
            k: v
            for k, v in sorted(os.environ.items())
            if k.startswith("NIXPKGS_ALLOW_")
        },
    }


def build_cache_key(inputs: BaseEvalCacheKeyInputs) -> BaseEvalCacheKey | None:
    """Build the strict composite cache key, or return None if inputs cannot be fingerprinted."""
    if not is_full_commit_sha(inputs.base_rev) or any(
        not is_full_commit_sha(rev) for rev in inputs.included_pr_revs
    ):
        return None

    # --pkgs is interpolated into the evaluator expression. Only cache
    # static attribute selectors, whose meaning is independent of the caller.
    pkgs = inputs.build_config.pkgs
    if pkgs is not None and not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_'-]*", pkgs):
        return None

    config_sha = _config_digest(inputs)
    if config_sha is None or not _standard_nix_path(inputs):
        return None
    settings_sha = _nix_settings_digest()
    if settings_sha is None:
        return None

    list_packages_nix_sha = _sha256_file(LIST_PACKAGES_NIX_PATH)
    if list_packages_nix_sha is None:
        return None

    build_config = inputs.build_config
    material: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "base_rev": inputs.base_rev.lower(),
        "included_pr_revs": [rev.lower() for rev in inputs.included_pr_revs],
        "systems": sorted(inputs.systems),
        "pkgs": build_config.pkgs,
        "check_meta": inputs.check_meta,
        "allow": {
            "aliases": build_config.allow.aliases,
            "ifd": build_config.allow.ifd,
            "url_literals": build_config.allow.url_literals,
        },
        "extra_nixpkgs_config": inputs.extra_nixpkgs_config,
        "nixpkgs_config_sha256": config_sha,
        "nix_settings_sha256": settings_sha,
        "options": [list(pair) for pair in build_config.options],
        "store": build_config.store,
        "eval_store": build_config.eval_store,
        "host_system": current_system(),
        "nix_env": _collect_nix_env(),
        "list_packages_nix_sha256": list_packages_nix_sha,
        "tools": {
            "nixpkgs_review": _nixpkgs_review_version(),
            "nix": _binary_identity("nix"),
            "nix_eval_jobs": _binary_identity("nix-eval-jobs"),
        },
    }
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return BaseEvalCacheKey(digest=_sha256_bytes(canonical))


def cache_entry_path(cache_dir: Path, key_digest: str) -> Path:
    return cache_dir / f"{_CACHE_PREFIX}{key_digest}{CACHE_FILE_SUFFIX}"


def cache_lock_path(cache_dir: Path, key_digest: str) -> Path:
    return cache_dir / f"{_CACHE_PREFIX}{key_digest}{LOCK_FILE_SUFFIX}"


def _validate_payload(
    raw_payload: object, expected_systems: set[System]
) -> dict[System, list[tuple[str, str, str, str | None, str | None]]] | None:
    if not isinstance(raw_payload, dict):
        return None
    if set(raw_payload.keys()) != expected_systems:
        return None
    parsed: dict[System, list[tuple[str, str, str, str | None, str | None]]] = {}
    for system, raw_list in raw_payload.items():
        if not isinstance(system, str) or not isinstance(raw_list, list):
            return None
        pkgs: list[tuple[str, str, str, str | None, str | None]] = []
        for item in raw_list:
            if not isinstance(item, list) or len(item) != 5:
                return None
            pname, version, attr_path, store_path, position = item
            if (
                not isinstance(pname, str)
                or not isinstance(version, str)
                or not isinstance(attr_path, str)
                or (store_path is not None and not isinstance(store_path, str))
                or (position is not None and not isinstance(position, str))
            ):
                return None
            pkgs.append((pname, version, attr_path, store_path, position))
        parsed[system] = pkgs
    return parsed


def _header_is_valid(
    header_bytes: bytes, payload_bytes: bytes, key: BaseEvalCacheKey
) -> bool:
    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(header, dict):
        return False
    expected_payload_sha = header.get("payload_sha256")
    return (
        header.get("schema_version") == CACHE_SCHEMA_VERSION
        and header.get("status") == "complete"
        and header.get("cache_key") == key.digest
        and isinstance(expected_payload_sha, str)
        and _sha256_bytes(payload_bytes) == expected_payload_sha
    )


def read_cache_entry(
    cache_dir: Path,
    key: BaseEvalCacheKey,
    expected_systems: set[System],
) -> tuple[
    str, dict[System, list[tuple[str, str, str, str | None, str | None]]] | None
]:
    """Read and strictly validate a cache entry.

    Returns `(status, packages)` where status is one of:
    `"hit"`, `"miss"`, or `"corrupt"`.
    """
    target = cache_entry_path(cache_dir, key.digest)
    try:
        with gzip.open(target, "rb") as fh:
            header_line = fh.readline()
            payload_line = fh.readline()
            trailing = fh.read(1)
    except FileNotFoundError:
        return ("miss", None)
    except (OSError, EOFError, zlib.error):
        return ("corrupt", None)

    header_bytes = header_line.rstrip(b"\r\n")
    payload_bytes = payload_line.rstrip(b"\r\n")
    if (
        not header_line
        or not payload_line
        or trailing
        or not _header_is_valid(header_bytes, payload_bytes, key)
    ):
        return ("corrupt", None)

    try:
        raw_payload: object = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ("corrupt", None)

    validated = _validate_payload(raw_payload, expected_systems)
    if validated is None:
        return ("corrupt", None)

    with contextlib.suppress(OSError):
        os.utime(target, None)
    return ("hit", validated)


def write_cache_entry_atomic(
    cache_dir: Path,
    key: BaseEvalCacheKey,
    packages: dict[System, list[tuple[str, str, str, str | None, str | None]]],
) -> Path:
    """Atomically write a verified, deterministic gzipped JSONL cache entry."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    # A literal "foo.bar" and nested foo.bar flatten to the same attr_path.
    # differences() keeps the last record, so each list must retain its order.
    payload_bytes = json.dumps(packages, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    header = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "status": "complete",
        "cache_key": key.digest,
        "payload_sha256": _sha256_bytes(payload_bytes),
    }
    header_bytes = json.dumps(header, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )

    target = cache_entry_path(cache_dir, key.digest)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{key.digest[:16]}.",
        suffix=".tmp",
        dir=cache_dir,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_fh:
            with gzip.GzipFile(
                filename="", mode="wb", fileobj=raw_fh, compresslevel=1, mtime=0
            ) as gz_fh:
                gz_fh.write(header_bytes)
                gz_fh.write(b"\n")
                gz_fh.write(payload_bytes)
                gz_fh.write(b"\n")
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        tmp_path.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


@contextlib.contextmanager
def _key_lock(
    path: Path,
    mode: int,
    *,
    on_wait: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Retry if eviction removed this lock file while we waited for it."""
    while True:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                if mode & fcntl.LOCK_NB:
                    raise
                if on_wait is not None:
                    on_wait()
                    on_wait = None
                fcntl.flock(fd, mode)
            try:
                current = path.lstat()
            except FileNotFoundError:
                continue
            if os.path.samestat(os.fstat(fd), current):
                yield
                return
        finally:
            os.close(fd)


_CACHE_NAME = re.compile(
    re.escape(_CACHE_PREFIX)
    + r"([0-9a-f]{64})("
    + "|".join(map(re.escape, (CACHE_FILE_SUFFIX, LOCK_FILE_SUFFIX, ".pin")))
    + ")"
)


def _scan_cache_entries(cache_dir: Path) -> tuple[dict[str, int], set[str]]:
    """Return entry mtimes and keys with locks but no published entry."""
    entries: dict[str, int] = {}
    locks: set[str] = set()
    with contextlib.suppress(OSError), os.scandir(cache_dir) as it:
        for entry in it:
            match = _CACHE_NAME.fullmatch(entry.name)
            if match is None:
                continue
            digest, suffix = match.groups()
            with contextlib.suppress(OSError):
                if not entry.is_file(follow_symlinks=False):
                    continue
                if suffix == CACHE_FILE_SUFFIX:
                    entries[digest] = entry.stat(follow_symlinks=False).st_mtime_ns
                else:
                    locks.add(digest)
    return entries, locks - entries.keys()


def prune_cache(cache_dir: Path, max_entries: int) -> list[Path]:
    """Only evict idle entries that are still as old as the scan observed."""
    if max_entries < 1:
        return []
    # Serialize scans after releasing the evaluation locks. Otherwise a stale
    # scan can lock an entry just touched by a waiter, causing the waiter's
    # own nonblocking prune to skip it before the stale scan backs off too.
    with (
        contextlib.suppress(OSError),
        _key_lock(cache_dir / f"{_CACHE_PREFIX}prune", fcntl.LOCK_EX),
    ):
        return _prune_idle_entries(cache_dir, max_entries)
    return []


def _prune_idle_entries(cache_dir: Path, max_entries: int) -> list[Path]:
    entries, orphans = _scan_cache_entries(cache_dir)
    expired = sorted(entries, key=entries.__getitem__)[:-max_entries]
    removed: list[Path] = []
    for digest in [*expired, *orphans]:
        entry = cache_entry_path(cache_dir, digest)
        lock = cache_lock_path(cache_dir, digest)
        pin = lock.with_suffix(".pin")
        # A shared pin spans both waiting for the evaluator and reading its
        # result. An exclusive try-lock cannot steal the result at handoff.
        with (
            contextlib.suppress(OSError),
            _key_lock(pin, fcntl.LOCK_EX | fcntl.LOCK_NB),
            _key_lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ):
            try:
                current = entry.lstat()
            except FileNotFoundError:
                # An interrupted or failed evaluator can leave only its locks.
                pass
            else:
                # A writer may have published since the scan, even for a key
                # that appeared orphaned. Only evict the observed old entry.
                if entries.get(digest) != current.st_mtime_ns or not stat.S_ISREG(
                    current.st_mode
                ):
                    continue
                entry.unlink()
                removed.append(entry)
            lock.unlink()
            pin.unlink()
    return removed


def get_or_compute_base_packages(
    *,
    cache_config: BaseEvalCacheConfig,
    key: BaseEvalCacheKey | None,
    systems: set[System],
    evaluator: Callable[
        [], dict[System, list[tuple[str, str, str, str | None, str | None]]]
    ],
    on_wait: Callable[[str], None] | None = None,
) -> BaseEvalCacheResult:
    """Lookup cached base packages with per-key flock singleflight, or run `evaluator`."""
    if not cache_config.enabled or cache_config.max_entries < 1 or key is None:
        return BaseEvalCacheResult(
            status="bypass", cache_key=None, packages=evaluator()
        )

    cache_dir = cache_config.cache_dir or default_base_eval_cache_dir()
    if cache_dir is None:
        return BaseEvalCacheResult(
            status="bypass", cache_key=None, packages=evaluator()
        )

    # Lock-free fast path on warm hit (writes are atomic via os.replace).
    fast_status, fast_pkgs = read_cache_entry(cache_dir, key, systems)
    if fast_status == "hit" and fast_pkgs is not None:
        return BaseEvalCacheResult(
            status="hit", cache_key=key.digest, packages=fast_pkgs
        )

    # Prepare cache dir and acquire per-key singleflight lock.
    with contextlib.ExitStack() as stack:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            # ExitStack unwinds in reverse order. Prune after releasing both
            # locks, including when evaluation or publication raises.
            stack.callback(prune_cache, cache_dir, cache_config.max_entries)
            lock_file = cache_lock_path(cache_dir, key.digest)
            stack.enter_context(_key_lock(lock_file.with_suffix(".pin"), fcntl.LOCK_SH))
            stack.enter_context(
                _key_lock(
                    lock_file,
                    fcntl.LOCK_EX,
                    on_wait=(
                        (lambda: on_wait(key.digest)) if on_wait is not None else None
                    ),
                )
            )
        except OSError as exc:
            warn(
                f"Base eval cache unavailable at {cache_dir} ({exc}); running live evaluation"
            )
            return BaseEvalCacheResult(
                status="bypass", cache_key=key.digest, packages=evaluator()
            )

        status, packages = read_cache_entry(cache_dir, key, systems)
        if packages is None:
            if status == "corrupt":
                target = cache_entry_path(cache_dir, key.digest)
                warn(
                    f"Corrupt base eval cache entry {target}; removing and re-evaluating"
                )
                with contextlib.suppress(OSError):
                    target.unlink(missing_ok=True)

            packages = evaluator()
            try:
                write_cache_entry_atomic(cache_dir, key, packages)
            except OSError as exc:
                warn(f"Failed to write base eval cache in {cache_dir}: {exc}")
                return BaseEvalCacheResult(
                    status="bypass", cache_key=key.digest, packages=packages
                )
            status = "miss"

    return BaseEvalCacheResult(status=status, cache_key=key.digest, packages=packages)
