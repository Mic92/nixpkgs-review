"""Native `branch_rev`-keyed cache for base `list_packages` evaluations.

Uses a strict composite SHA-256 key over every input that affects
`list_packages(..., check_meta=False)`, per-key POSIX `flock` singleflight
deduplication, atomic temp-file writes with SHA-256 payload verification, and
bounded LRU eviction.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .utils import ROOT, System, current_system, warn

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator

    from .nix import BuildConfig

CACHE_SCHEMA_VERSION: Final[int] = 1
DEFAULT_MAX_ENTRIES: Final[int] = 16
CACHE_FILE_SUFFIX: Final[str] = ".jsonl.gz"
LOCK_FILE_SUFFIX: Final[str] = ".lock"
LIST_PACKAGES_NIX_PATH: Final[Path] = ROOT.joinpath("nix/listPackages.nix")

_FULL_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}$")
_TRUTHY_ENV_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class BaseEvalCacheConfig:
    """Configuration for the base `list_packages` evaluation cache."""

    enabled: bool = True
    cache_dir: Path | None = None
    max_entries: int = DEFAULT_MAX_ENTRIES


@dataclass(frozen=True)
class BaseEvalCacheKeyInputs:
    """All inputs that determine the output of `list_packages`."""

    base_rev: str
    included_pr_revs: list[str]
    systems: set[System]
    build_config: BuildConfig
    extra_nixpkgs_config: str
    check_meta: bool = False
    worktree_dir: Path | None = None


@dataclass(frozen=True)
class BaseEvalCacheKey:
    """Canonical key digest and structured metadata for a cached base evaluation."""

    digest: str
    material: dict[str, Any]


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
    cache_dir = Path(raw_dir).expanduser().absolute() if raw_dir is not None else None
    raw_max = getattr(args, "base_eval_cache_max_entries", None)
    max_entries = (
        max(0, int(raw_max)) if raw_max is not None else default_max_entries_from_env()
    )
    return BaseEvalCacheConfig(
        enabled=not disabled,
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


def _fingerprint_overlay_path(path: Path) -> dict[str, Any]:
    if not path.exists() and not path.is_symlink():
        return {"kind": "missing"}
    if path.is_symlink():
        return {"kind": "symlink", "target": str(path.readlink())}
    if path.is_file():
        return {"kind": "file", "sha256": _sha256_file(path)}
    if path.is_dir():
        entries: list[list[str | None]] = []
        for root, dirs, files in os.walk(path, followlinks=False):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            rel_root = root_path.relative_to(path)
            for d in dirs:
                d_path = root_path / d
                rel = (rel_root / d).as_posix()
                if d_path.is_symlink():
                    entries.append([rel, "symlink", str(d_path.readlink())])
                else:
                    entries.append([rel, "dir", None])
            for f in files:
                f_path = root_path / f
                rel = (rel_root / f).as_posix()
                if f_path.is_symlink():
                    entries.append([rel, "symlink", str(f_path.readlink())])
                else:
                    entries.append([rel, "file", _sha256_file(f_path)])
        return {"kind": "dir", "entries": entries}
    return {"kind": "other"}


def _normalize_nix_path(nix_path: str, worktree_dir: Path | None) -> list[list[Any]]:
    resolved_worktree = worktree_dir.resolve() if worktree_dir is not None else None
    normalized: list[list[Any]] = []
    for token in nix_path.split():
        key, sep, value = token.partition("=")
        if sep and key == "nixpkgs" and resolved_worktree is not None:
            try:
                if Path(value).resolve() == resolved_worktree:
                    normalized.append(["nixpkgs", "<worktree>"])
                    continue
            except OSError:
                pass
        if sep and key == "nixpkgs-overlays":
            normalized.append(
                ["nixpkgs-overlays", _fingerprint_overlay_path(Path(value))]
            )
            continue
        normalized.append(["raw", token])
    return normalized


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
    if not is_full_commit_sha(inputs.base_rev):
        return None
    if any(not is_full_commit_sha(rev) for rev in inputs.included_pr_revs):
        return None

    env_nixpkgs_config = os.environ.get("NIXPKGS_CONFIG")
    effective_config_path = (
        Path(env_nixpkgs_config)
        if env_nixpkgs_config
        else inputs.build_config.nixpkgs_config
    )
    effective_config_sha = _sha256_file(effective_config_path)
    if effective_config_sha is None:
        return None

    build_config_sha = _sha256_file(inputs.build_config.nixpkgs_config)
    if build_config_sha is None:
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
        "nixpkgs_config_sha256": effective_config_sha,
        "build_config_nixpkgs_config_sha256": build_config_sha,
        "options": [list(pair) for pair in build_config.options],
        "store": build_config.store,
        "eval_store": build_config.eval_store,
        "host_system": current_system(),
        "nix_path": _normalize_nix_path(build_config.nix_path, inputs.worktree_dir),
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
    return BaseEvalCacheKey(digest=_sha256_bytes(canonical), material=material)


def cache_entry_path(cache_dir: Path, key_digest: str) -> Path:
    return cache_dir / f"{key_digest}{CACHE_FILE_SUFFIX}"


def cache_lock_path(cache_dir: Path, key_digest: str) -> Path:
    return cache_dir / f"{key_digest}{LOCK_FILE_SUFFIX}"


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
        and header.get("key_material") == key.material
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
    except (OSError, EOFError, gzip.BadGzipFile):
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
    serialized_packages = {
        system: [
            list(item)
            for item in sorted(
                pkgs,
                key=lambda p: (p[2], p[3] or "", p[0], p[1], p[4] or ""),
            )
        ]
        for system, pkgs in sorted(packages.items())
    }
    payload_bytes = json.dumps(
        serialized_packages, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    header = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "status": "complete",
        "cache_key": key.digest,
        "key_material": key.material,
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


def _scan_cache_entries(cache_dir: Path) -> list[tuple[int, str, Path]]:
    entries: list[tuple[int, str, Path]] = []
    try:
        with os.scandir(cache_dir) as it:
            for entry in it:
                if entry.name.startswith(".") or not entry.name.endswith(
                    CACHE_FILE_SUFFIX
                ):
                    continue
                with contextlib.suppress(FileNotFoundError):
                    st = entry.stat(follow_symlinks=False)
                    key_digest = entry.name.removesuffix(CACHE_FILE_SUFFIX)
                    entries.append((st.st_mtime_ns, key_digest, Path(entry.path)))
    except OSError:
        return []
    return entries


def prune_cache(
    cache_dir: Path, max_entries: int, *, keep_key: str | None = None
) -> list[Path]:
    """Evict least-recently-used entries (oldest mtime) beyond `max_entries`."""
    if max_entries < 1:
        return []
    entries = _scan_cache_entries(cache_dir)
    if len(entries) <= max_entries:
        return []

    # Sort oldest first; never evict the key we just wrote.
    entries.sort(key=lambda item: (item[0], item[1]))
    to_remove = len(entries) - max_entries
    removed: list[Path] = []
    for _mtime_ns, key_digest, entry_path in entries:
        if len(removed) >= to_remove:
            break
        if keep_key is not None and key_digest == keep_key:
            continue
        try:
            entry_path.unlink()
        except OSError:
            continue
        removed.append(entry_path)
        _try_unlink_idle_lock(cache_dir, key_digest)
    return removed


def _try_unlink_idle_lock(cache_dir: Path, key_digest: str) -> None:
    """Remove an evicted entry's lock file only if no process holds it."""
    lock_file = cache_lock_path(cache_dir, key_digest)
    try:
        fd = os.open(lock_file, os.O_RDWR)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        try:
            st_fd = os.fstat(fd)
            st_path = lock_file.stat()
            if (
                st_fd.st_ino == st_path.st_ino
                and st_fd.st_dev == st_path.st_dev
                and not cache_entry_path(cache_dir, key_digest).exists()
            ):
                lock_file.unlink(missing_ok=True)
        except OSError:
            pass
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def _singleflight_lock(
    lock_path: Path,
    *,
    on_wait: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Acquire an inode-verified exclusive POSIX flock on `lock_path`.

    Verification prevents the classic unlinked-lockfile race when LRU pruning
    cleans up idle lock files concurrently.
    """
    waited = False
    while True:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if not waited and on_wait is not None:
                    on_wait()
                    waited = True
                fcntl.flock(fd, fcntl.LOCK_EX)

            st_fd = os.fstat(fd)
            try:
                st_path = lock_path.stat()
            except FileNotFoundError:
                os.close(fd)
                continue
            if st_fd.st_ino != st_path.st_ino or st_fd.st_dev != st_path.st_dev:
                os.close(fd)
                continue
            break
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise

    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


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
            lock_file = cache_lock_path(cache_dir, key.digest)
            stack.enter_context(
                _singleflight_lock(
                    lock_file,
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

        status, cached_pkgs = read_cache_entry(cache_dir, key, systems)
        if status == "hit" and cached_pkgs is not None:
            return BaseEvalCacheResult(
                status="hit", cache_key=key.digest, packages=cached_pkgs
            )
        if status == "corrupt":
            target = cache_entry_path(cache_dir, key.digest)
            warn(f"Corrupt base eval cache entry {target}; removing and re-evaluating")
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)

        computed = evaluator()
        try:
            write_cache_entry_atomic(cache_dir, key, computed)
            prune_cache(cache_dir, cache_config.max_entries, keep_key=key.digest)
        except OSError as exc:
            warn(f"Failed to write base eval cache in {cache_dir}: {exc}")
        return BaseEvalCacheResult(
            status="miss", cache_key=key.digest, packages=computed
        )
