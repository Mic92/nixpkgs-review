from __future__ import annotations

import concurrent.futures
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, mock_open, patch

import pytest

from nixpkgs_review.allow import AllowedFeatures
from nixpkgs_review.base_eval_cache import (
    CACHE_FILE_SUFFIX,
    CACHE_SCHEMA_VERSION,
    BaseEvalCacheConfig,
    BaseEvalCacheKey,
    BaseEvalCacheKeyInputs,
    base_eval_cache_config_from_args,
    build_cache_key,
    cache_entry_path,
    cache_lock_path,
    default_base_eval_cache_dir,
    get_or_compute_base_packages,
    prune_cache,
    read_cache_entry,
    write_cache_entry_atomic,
)
from nixpkgs_review.cli import main, parse_args
from nixpkgs_review.nix import BuildConfig
from nixpkgs_review.review import Package
from nixpkgs_review.review import list_packages as real_list_packages
from nixpkgs_review.utils import System, current_system

from .test_pr import (
    create_mock_diff_content,
    create_mock_pr_response,
    setup_repo_with_included_pr,
)

if TYPE_CHECKING:
    from .conftest import Helpers

_SHA_A = "a" * 40
_SHA_B = "b" * 40
_SHA_C = "c" * 40

PackageTuple = tuple[str, str, str, str | None, str | None]


@dataclass(frozen=True)
class _ConfigSpec:
    allow: tuple[str, ...] = ()
    worktree_dir: Path | None = None
    overlay_dir: Path | None = None
    extra_nix_path: str = ""
    config_content: str = "{ allowUnfree = true; }\n"
    pkgs: str | None = None
    options: tuple[tuple[str, str], ...] = ()
    store: str | None = None
    eval_store: str | None = None


def _make_config(
    tmp_path: Path, spec: _ConfigSpec | None = None
) -> tuple[BuildConfig, Path]:
    spec = spec or _ConfigSpec()
    wt = spec.worktree_dir or (tmp_path / "wt1" / "nixpkgs")
    wt.mkdir(parents=True, exist_ok=True)
    ov = spec.overlay_dir or (tmp_path / "ov1")
    ov.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "nixpkgs-config.nix"
    cfg.write_text(spec.config_content, encoding="utf-8")
    nix_path_parts = [f"nixpkgs={wt}", f"nixpkgs-overlays={ov}"]
    if spec.extra_nix_path:
        nix_path_parts.append(spec.extra_nix_path)
    return (
        BuildConfig(
            allow=AllowedFeatures(list(spec.allow)),
            nix_path=" ".join(nix_path_parts),
            nixpkgs_config=cfg,
            pkgs=spec.pkgs,
            options=spec.options,
            store=spec.store,
            eval_store=spec.eval_store,
        ),
        wt,
    )


@dataclass(frozen=True)
class _KeyOverrides:
    base_rev: str = _SHA_A
    included_pr_revs: tuple[str, ...] = ()
    systems: frozenset[System] = frozenset({"x86_64-linux"})
    extra_nixpkgs_config: str = "{ }"
    check_meta: bool = False


def _key_for(
    cfg: BuildConfig, wt: Path, overrides: _KeyOverrides | None = None
) -> BaseEvalCacheKey:
    ov = overrides or _KeyOverrides()
    key = build_cache_key(
        BaseEvalCacheKeyInputs(
            base_rev=ov.base_rev,
            included_pr_revs=list(ov.included_pr_revs),
            systems=set(ov.systems),
            build_config=cfg,
            extra_nixpkgs_config=ov.extra_nixpkgs_config,
            check_meta=ov.check_meta,
            worktree_dir=wt,
        )
    )
    assert key is not None
    return key


def _sample_packages(
    system: str = "x86_64-linux",
) -> dict[str, list[PackageTuple]]:
    return {
        system: [
            (
                "pkg1",
                "1.0",
                "pkg1",
                "/nix/store/11111111111111111111111111111111-pkg1-1.0",
                None,
            ),
            (
                "pkg2",
                "2.0",
                "pkg2",
                "/nix/store/22222222222222222222222222222222-pkg2-2.0",
                None,
            ),
        ]
    }


def _clear_nix_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in [
        "NIX_CONFIG",
        "NIX_CONF_DIR",
        "NIX_USER_CONF_FILES",
        "NIX_STORE_DIR",
        "NIX_REMOTE",
        "NIXPKGS_ALLOW_UNFREE",
    ]:
        monkeypatch.delenv(var, raising=False)


def test_cache_key_rejects_symbolic_and_short_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, wt = _make_config(tmp_path)
    monkeypatch.setenv("NIXPKGS_CONFIG", str(cfg.nixpkgs_config))

    for bad_rev in ["master", "HEAD", "a" * 39, "z" * 40, ""]:
        assert (
            build_cache_key(
                BaseEvalCacheKeyInputs(
                    base_rev=bad_rev,
                    included_pr_revs=[],
                    systems={"x86_64-linux"},
                    build_config=cfg,
                    extra_nixpkgs_config="{ }",
                    worktree_dir=wt,
                )
            )
            is None
        )

    assert (
        build_cache_key(
            BaseEvalCacheKeyInputs(
                base_rev=_SHA_A,
                included_pr_revs=["master"],
                systems={"x86_64-linux"},
                build_config=cfg,
                extra_nixpkgs_config="{ }",
                worktree_dir=wt,
            )
        )
        is None
    )


def test_cache_key_invalidation_revision_and_build_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_nix_env(monkeypatch)
    cfg, wt = _make_config(tmp_path)
    monkeypatch.setenv("NIXPKGS_CONFIG", str(cfg.nixpkgs_config))

    base_key = _key_for(cfg, wt)

    # Uppercase SHA, different worktree dir, and different empty overlay dir match.
    cfg_same, wt2 = _make_config(
        tmp_path,
        _ConfigSpec(
            worktree_dir=tmp_path / "wt2" / "nixpkgs",
            overlay_dir=tmp_path / "ov2",
        ),
    )
    assert (
        _key_for(cfg_same, wt2, _KeyOverrides(base_rev=_SHA_A.upper())).digest
        == base_key.digest
    )

    # base_rev, included_pr_revs (and order), systems, pkgs, check_meta
    assert _key_for(cfg, wt, _KeyOverrides(base_rev=_SHA_B)).digest != base_key.digest

    k_bc = _key_for(cfg, wt, _KeyOverrides(included_pr_revs=(_SHA_B, _SHA_C)))
    k_cb = _key_for(cfg, wt, _KeyOverrides(included_pr_revs=(_SHA_C, _SHA_B)))
    assert len({base_key.digest, k_bc.digest, k_cb.digest}) == 3

    k_multi_1 = _key_for(
        cfg, wt, _KeyOverrides(systems=frozenset({"x86_64-linux", "aarch64-linux"}))
    )
    k_multi_2 = _key_for(
        cfg, wt, _KeyOverrides(systems=frozenset({"aarch64-linux", "x86_64-linux"}))
    )
    assert k_multi_1.digest == k_multi_2.digest
    assert k_multi_1.digest != base_key.digest

    cfg_pkgs, _ = _make_config(tmp_path, _ConfigSpec(pkgs="pkgsMusl"))
    assert _key_for(cfg_pkgs, wt).digest != base_key.digest
    assert _key_for(cfg, wt, _KeyOverrides(check_meta=True)).digest != base_key.digest

    # allow flags, extra_nixpkgs_config, rendered nixpkgs_config content
    for feat in ["aliases", "ifd", "url-literals"]:
        cfg_allow, _ = _make_config(tmp_path, _ConfigSpec(allow=(feat,)))
        assert _key_for(cfg_allow, wt).digest != base_key.digest

    assert (
        _key_for(
            cfg, wt, _KeyOverrides(extra_nixpkgs_config="{ allowBroken = false; }")
        ).digest
        != base_key.digest
    )

    cfg_content, _ = _make_config(
        tmp_path, _ConfigSpec(config_content="{ allowUnfree = false; }\n")
    )
    monkeypatch.setenv("NIXPKGS_CONFIG", str(cfg_content.nixpkgs_config))
    assert _key_for(cfg_content, wt).digest != base_key.digest

    # options (including repeated option order), store, eval_store
    cfg, wt = _make_config(tmp_path)
    monkeypatch.setenv("NIXPKGS_CONFIG", str(cfg.nixpkgs_config))
    cfg_opt1, _ = _make_config(
        tmp_path, _ConfigSpec(options=(("cores", "4"), ("cores", "8")))
    )
    cfg_opt2, _ = _make_config(
        tmp_path, _ConfigSpec(options=(("cores", "8"), ("cores", "4")))
    )
    assert (
        len(
            {
                base_key.digest,
                _key_for(cfg_opt1, wt).digest,
                _key_for(cfg_opt2, wt).digest,
            }
        )
        == 3
    )

    cfg_store, _ = _make_config(
        tmp_path, _ConfigSpec(store=f"local?root={tmp_path / 'store'}")
    )
    cfg_estore, _ = _make_config(tmp_path, _ConfigSpec(eval_store="auto"))
    assert (
        len(
            {
                base_key.digest,
                _key_for(cfg_store, wt).digest,
                _key_for(cfg_estore, wt).digest,
            }
        )
        == 3
    )


def test_cache_key_invalidation_overlays_env_and_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_nix_env(monkeypatch)
    cfg, wt = _make_config(tmp_path)
    monkeypatch.setenv("NIXPKGS_CONFIG", str(cfg.nixpkgs_config))
    base_key = _key_for(cfg, wt)

    # Non-empty overlay file and extra NIX_PATH entry
    ov_nonempty = tmp_path / "ov_nonempty"
    ov_nonempty.mkdir()
    (ov_nonempty / "custom.nix").write_text("self: super: {}\n", encoding="utf-8")
    cfg_ov, _ = _make_config(tmp_path, _ConfigSpec(overlay_dir=ov_nonempty))
    assert _key_for(cfg_ov, wt).digest != base_key.digest

    cfg_np, _ = _make_config(
        tmp_path, _ConfigSpec(extra_nix_path=f"extra={tmp_path / 'foo'}")
    )
    assert _key_for(cfg_np, wt).digest != base_key.digest

    # host_system
    with patch(
        "nixpkgs_review.base_eval_cache.current_system", return_value="aarch64-darwin"
    ):
        assert _key_for(cfg, wt).digest != base_key.digest

    # Nix environment variables
    for env_var, env_val in [
        ("NIX_CONFIG", "sandbox = false"),
        ("NIX_STORE_DIR", str(tmp_path / "custom-store")),
        ("NIX_REMOTE", "local"),
        ("NIXPKGS_ALLOW_UNFREE", "1"),
    ]:
        with monkeypatch.context() as mp:
            mp.setenv(env_var, env_val)
            assert _key_for(cfg, wt).digest != base_key.digest

    # listPackages.nix hash and tool versions
    alt_list_nix = tmp_path / "listPackages.nix"
    alt_list_nix.write_text("# modified\n", encoding="utf-8")
    with patch("nixpkgs_review.base_eval_cache.LIST_PACKAGES_NIX_PATH", alt_list_nix):
        assert _key_for(cfg, wt).digest != base_key.digest

    with patch(
        "nixpkgs_review.base_eval_cache._binary_identity",
        side_effect=lambda name: {
            "realpath": f"/fake/{name}",
            "version": "9.9.9",
            "sha256": "0" * 64,
        },
    ):
        assert _key_for(cfg, wt).digest != base_key.digest


def test_corrupt_truncated_and_checksum_mismatch_recovery(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "cache"
    key = BaseEvalCacheKey(
        digest=hashlib.sha256(b"test-corrupt").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "base_rev": _SHA_A},
    )
    systems = {"x86_64-linux"}
    expected = _sample_packages("x86_64-linux")
    target = cache_entry_path(cache_dir, key.digest)
    cache_cfg = BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir, max_entries=16)

    def _make_gz(header: dict[str, Any], payload: object) -> bytes:
        header_b = json.dumps(header, sort_keys=True, separators=(",", ":")).encode()
        payload_b = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return gzip.compress(header_b + b"\n" + payload_b + b"\n", mtime=0)

    valid_payload = {"x86_64-linux": [list(p) for p in expected["x86_64-linux"]]}
    valid_payload_sha = hashlib.sha256(
        json.dumps(valid_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    corrupt_cases: list[bytes] = [
        b"not-gzip-at-all",
        gzip.compress(b"truncated")[:8],
        gzip.compress(b"not json\n{}\n"),
        _make_gz(
            {
                "schema_version": CACHE_SCHEMA_VERSION + 1,
                "status": "complete",
                "cache_key": key.digest,
                "key_material": key.material,
                "payload_sha256": valid_payload_sha,
            },
            valid_payload,
        ),
        _make_gz(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "status": "partial",
                "cache_key": key.digest,
                "key_material": key.material,
                "payload_sha256": valid_payload_sha,
            },
            valid_payload,
        ),
        _make_gz(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "status": "complete",
                "cache_key": key.digest,
                "key_material": {"tampered": True},
                "payload_sha256": valid_payload_sha,
            },
            valid_payload,
        ),
        _make_gz(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "status": "complete",
                "cache_key": key.digest,
                "key_material": key.material,
                "payload_sha256": "0" * 64,
            },
            valid_payload,
        ),
        _make_gz(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "status": "complete",
                "cache_key": key.digest,
                "key_material": key.material,
                "payload_sha256": hashlib.sha256(b"{}").hexdigest(),
            },
            {},
        ),
    ]

    for idx, corrupt_bytes in enumerate(corrupt_cases):
        cache_dir.mkdir(parents=True, exist_ok=True)
        target.write_bytes(corrupt_bytes)
        eval_calls = 0

        def _eval() -> dict[str, list[PackageTuple]]:
            nonlocal eval_calls
            eval_calls += 1
            return expected

        warnings: list[str] = []
        with patch("nixpkgs_review.base_eval_cache.warn", side_effect=warnings.append):
            res = get_or_compute_base_packages(
                cache_config=cache_cfg, key=key, systems=systems, evaluator=_eval
            )
        assert res.status == "miss", f"case {idx} should recover via miss"
        assert eval_calls == 1
        assert res.packages == expected
        assert any("Corrupt base eval cache entry" in msg for msg in warnings)

        hit_status, hit_pkgs = read_cache_entry(cache_dir, key, systems)
        assert hit_status == "hit"
        assert hit_pkgs == expected


def test_interrupted_writer_cleans_up_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    key = BaseEvalCacheKey(
        digest=hashlib.sha256(b"interrupt-test").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "base_rev": _SHA_A},
    )

    def _boom(_self: Path, _dst: Path) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", _boom)

    with pytest.raises(KeyboardInterrupt):
        write_cache_entry_atomic(cache_dir, key, _sample_packages())

    assert not cache_entry_path(cache_dir, key.digest).exists()
    assert not list(cache_dir.glob("*.tmp"))


def test_lru_eviction_updates_mtime_on_hit(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    systems = {"x86_64-linux"}
    pkgs = _sample_packages("x86_64-linux")

    keys = [
        BaseEvalCacheKey(
            digest=hashlib.sha256(f"lru-{i}".encode()).hexdigest(),
            material={"schema_version": CACHE_SCHEMA_VERSION, "idx": i},
        )
        for i in range(4)
    ]

    base_time = time.time() - 100.0
    for i in range(3):
        p = write_cache_entry_atomic(cache_dir, keys[i], pkgs)
        cache_lock_path(cache_dir, keys[i].digest).touch()
        os.utime(p, (base_time + i * 10, base_time + i * 10))

    # Touch K0 via a cache hit so K1 becomes the least-recently-used entry.
    status, loaded = read_cache_entry(cache_dir, keys[0], systems)
    assert status == "hit"
    assert loaded == pkgs

    # Write K3 and prune to max_entries=3 -> K1 must be evicted, K0/K2/K3 kept.
    write_cache_entry_atomic(cache_dir, keys[3], pkgs)
    evicted = prune_cache(cache_dir, max_entries=3, keep_key=keys[3].digest)
    assert evicted == [cache_entry_path(cache_dir, keys[1].digest)]

    assert cache_entry_path(cache_dir, keys[0].digest).exists()
    assert not cache_entry_path(cache_dir, keys[1].digest).exists()
    assert not cache_lock_path(cache_dir, keys[1].digest).exists()
    assert cache_entry_path(cache_dir, keys[2].digest).exists()
    assert cache_entry_path(cache_dir, keys[3].digest).exists()


def test_readonly_cache_dir_graceful_fallback_and_warm_hit(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX read-only directory permissions")

    systems = {"x86_64-linux"}
    pkgs = _sample_packages("x86_64-linux")
    key_miss = BaseEvalCacheKey(
        digest=hashlib.sha256(b"ro-miss").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "k": "miss"},
    )
    key_hit = BaseEvalCacheKey(
        digest=hashlib.sha256(b"ro-hit").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "k": "hit"},
    )

    cache_dir = tmp_path / "ro-cache"
    cache_dir.mkdir()
    write_cache_entry_atomic(cache_dir, key_hit, pkgs)
    cache_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        cache_cfg = BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir)

        eval_calls = 0

        def _should_not_run() -> dict[str, list[PackageTuple]]:
            nonlocal eval_calls
            eval_calls += 1
            return pkgs

        hit_res = get_or_compute_base_packages(
            cache_config=cache_cfg,
            key=key_hit,
            systems=systems,
            evaluator=_should_not_run,
        )
        assert hit_res.status == "hit"
        assert eval_calls == 0

        miss_calls = 0

        def _live() -> dict[str, list[PackageTuple]]:
            nonlocal miss_calls
            miss_calls += 1
            return pkgs

        warnings: list[str] = []
        with patch("nixpkgs_review.base_eval_cache.warn", side_effect=warnings.append):
            miss_res = get_or_compute_base_packages(
                cache_config=cache_cfg, key=key_miss, systems=systems, evaluator=_live
            )
        assert miss_res.status == "bypass"
        assert miss_calls == 1
        assert miss_res.packages == pkgs
        assert any("Base eval cache unavailable" in msg for msg in warnings)
    finally:
        cache_dir.chmod(stat.S_IRWXU)


def test_evaluator_oserror_not_swallowed_or_retried(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    key = BaseEvalCacheKey(
        digest=hashlib.sha256(b"eval-oserror").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "k": "err"},
    )
    calls = 0

    def _failing_eval() -> dict[str, list[PackageTuple]]:
        nonlocal calls
        calls += 1
        msg = "nix-eval-jobs missing"
        raise FileNotFoundError(msg)

    with pytest.raises(FileNotFoundError, match="nix-eval-jobs missing"):
        get_or_compute_base_packages(
            cache_config=BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir),
            key=key,
            systems={"x86_64-linux"},
            evaluator=_failing_eval,
        )
    assert calls == 1


def test_singleflight_multithread_runs_evaluator_once(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    key = BaseEvalCacheKey(
        digest=hashlib.sha256(b"sf-threads").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "k": "threads"},
    )
    systems = {"x86_64-linux"}
    pkgs = _sample_packages("x86_64-linux")
    cache_cfg = BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir)

    barrier = threading.Barrier(8)
    eval_calls = 0
    eval_lock = threading.Lock()
    waits = 0

    def _worker() -> str:
        barrier.wait()

        def _slow_eval() -> dict[str, list[PackageTuple]]:
            nonlocal eval_calls
            with eval_lock:
                eval_calls += 1
            time.sleep(0.25)
            return pkgs

        def _on_wait(_digest: str) -> None:
            nonlocal waits
            with eval_lock:
                waits += 1

        res = get_or_compute_base_packages(
            cache_config=cache_cfg,
            key=key,
            systems=systems,
            evaluator=_slow_eval,
            on_wait=_on_wait,
        )
        assert res.packages == pkgs
        return res.status

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda _: _worker(), range(8)))

    assert eval_calls == 1
    assert statuses.count("miss") == 1
    assert statuses.count("hit") == 7
    assert waits >= 1
    assert not list(cache_dir.glob("*.tmp"))


def test_singleflight_multiprocess_runs_evaluator_once(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    counter_file = tmp_path / "eval_count.log"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    go_file = tmp_path / "go"

    worker_script = """
import hashlib, json, os, sys, time
from pathlib import Path
from nixpkgs_review.base_eval_cache import (
    CACHE_SCHEMA_VERSION,
    BaseEvalCacheConfig,
    BaseEvalCacheKey,
    get_or_compute_base_packages,
)

cache_dir = Path(sys.argv[1])
counter_file = Path(sys.argv[2])
ready_file = Path(sys.argv[3])
go_file = Path(sys.argv[4])

key = BaseEvalCacheKey(
    digest=hashlib.sha256(b"sf-multiprocess").hexdigest(),
    material={"schema_version": CACHE_SCHEMA_VERSION, "k": "mp"},
)
pkgs = {
    "x86_64-linux": [
        ("pkg1", "1.0", "pkg1", "/nix/store/11111111111111111111111111111111-pkg1-1.0", None)
    ]
}

ready_file.touch()
while not go_file.exists():
    time.sleep(0.01)

def _slow_eval():
    with counter_file.open("a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\\n")
        fh.flush()
    time.sleep(0.35)
    return pkgs

res = get_or_compute_base_packages(
    cache_config=BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir),
    key=key,
    systems={"x86_64-linux"},
    evaluator=_slow_eval,
)
assert res.packages == pkgs
print(json.dumps({"status": res.status, "pid": os.getpid()}))
"""
    script_path = tmp_path / "worker.py"
    script_path.write_text(worker_script, encoding="utf-8")

    env = os.environ.copy()
    repo_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = (
        f"{repo_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else repo_root
    )

    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(script_path),
                str(cache_dir),
                str(counter_file),
                str(ready_dir / f"w{i}"),
                str(go_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for i in range(4)
    ]

    deadline = time.monotonic() + 10.0
    while len(list(ready_dir.iterdir())) < 4:
        assert time.monotonic() < deadline, "workers did not become ready"
        time.sleep(0.02)
    go_file.touch()

    statuses: list[str] = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=20)
        assert proc.returncode == 0, f"worker failed: {stderr}"
        statuses.append(json.loads(stdout.strip())["status"])

    eval_pids = counter_file.read_text(encoding="utf-8").splitlines()
    assert len(eval_pids) == 1
    assert statuses.count("miss") == 1
    assert statuses.count("hit") == 3
    assert not list(cache_dir.glob("*.tmp"))


def test_singleflight_releases_lock_when_first_evaluator_fails(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    key = BaseEvalCacheKey(
        digest=hashlib.sha256(b"sf-fail").hexdigest(),
        material={"schema_version": CACHE_SCHEMA_VERSION, "k": "fail"},
    )
    systems = {"x86_64-linux"}
    pkgs = _sample_packages("x86_64-linux")
    cache_cfg = BaseEvalCacheConfig(enabled=True, cache_dir=cache_dir)

    entered_first = threading.Event()

    def _first() -> None:
        def _fail_eval() -> dict[str, list[PackageTuple]]:
            entered_first.set()
            time.sleep(0.15)
            msg = "eval boom"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="eval boom"):
            get_or_compute_base_packages(
                cache_config=cache_cfg, key=key, systems=systems, evaluator=_fail_eval
            )

    t1 = threading.Thread(target=_first)
    t1.start()
    assert entered_first.wait(timeout=5.0)

    res2 = get_or_compute_base_packages(
        cache_config=cache_cfg,
        key=key,
        systems=systems,
        evaluator=lambda: pkgs,
    )
    t1.join(timeout=5.0)
    assert res2.status == "miss"
    assert res2.packages == pkgs
    assert read_cache_entry(cache_dir, key, systems) == ("hit", pkgs)


def test_cli_flags_and_env_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR", raising=False)
    monkeypatch.delenv("NIXPKGS_REVIEW_NO_BASE_EVAL_CACHE", raising=False)
    monkeypatch.delenv("NIXPKGS_REVIEW_BASE_EVAL_CACHE_MAX_ENTRIES", raising=False)
    monkeypatch.setenv("NIXPKGS_REVIEW_CACHE_DIR", str(tmp_path / "root-cache"))

    assert (
        default_base_eval_cache_dir()
        == (tmp_path / "root-cache" / "nixpkgs-review" / "base-eval-cache").absolute()
    )

    monkeypatch.setenv("NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR", str(tmp_path / "explicit"))
    assert default_base_eval_cache_dir() == (tmp_path / "explicit").absolute()

    args = parse_args(
        "nixpkgs-review",
        [
            "rev",
            "HEAD",
            "--base-eval-cache-dir",
            str(tmp_path / "cli-dir"),
            "--base-eval-cache-max-entries",
            "7",
        ],
    )
    cfg = base_eval_cache_config_from_args(args)
    assert cfg.enabled is True
    assert cfg.cache_dir == (tmp_path / "cli-dir").absolute()
    assert cfg.max_entries == 7

    args_disabled = parse_args(
        "nixpkgs-review", ["rev", "HEAD", "--no-base-eval-cache"]
    )
    assert base_eval_cache_config_from_args(args_disabled).enabled is False

    monkeypatch.setenv("NIXPKGS_REVIEW_NO_BASE_EVAL_CACHE", "1")
    args_env_disabled = parse_args("nixpkgs-review", ["rev", "HEAD"])
    assert base_eval_cache_config_from_args(args_env_disabled).enabled is False

    with pytest.raises(SystemExit):
        parse_args(
            "nixpkgs-review", ["rev", "HEAD", "--base-eval-cache-max-entries", "-1"]
        )


def test_end_to_end_rev_hit_miss_parity_and_branch_rev_invalidation(
    helpers: Helpers,
) -> None:
    """Verify real nix-eval-jobs hit/miss parity and branch_rev invalidation."""
    with helpers.nixpkgs() as nixpkgs:
        subprocess.run(["git", "checkout", "-b", "pr1"], check=True)
        nixpkgs.path.joinpath("pkg1.txt").write_text("pr1")
        subprocess.run(["git", "add", "pkg1.txt"], check=True)
        subprocess.run(["git", "commit", "-m", "pr1 change"], check=True)
        commit_pr1 = subprocess.run(
            ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

        subprocess.run(["git", "checkout", "-b", "pr2", "master"], check=True)
        nixpkgs.path.joinpath("pkg1.txt").write_text("pr2")
        subprocess.run(["git", "add", "pkg1.txt"], check=True)
        subprocess.run(["git", "commit", "-m", "pr2 change"], check=True)
        commit_pr2 = subprocess.run(
            ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

        cache_dir = nixpkgs.path.parent / "base-cache"
        eval_calls: list[bool] = []

        def _counting_list_packages(
            build_config: BuildConfig,
            systems: set[System],
            *,
            check_meta: bool = False,
        ) -> dict[System, list[Package]]:
            eval_calls.append(check_meta)
            return real_list_packages(build_config, systems, check_meta=check_meta)

        common_args = [
            "--remote",
            str(nixpkgs.remote),
            "--run",
            "exit 0",
            "--build-graph",
            "nix",
            "--extra-nixpkgs-config",
            "{ pkgCount = 3; }",
        ]

        with patch(
            "nixpkgs_review.review.list_packages", side_effect=_counting_list_packages
        ):
            # Reference uncached run for pr2
            uncached_pr2 = Path(
                main(
                    "nixpkgs-review",
                    ["rev", commit_pr2, "--no-base-eval-cache", *common_args],
                )
            )
            assert eval_calls == [False, True]

            # Cold cached run for pr1 (miss -> populates cache)
            eval_calls.clear()
            cached_pr1 = Path(
                main(
                    "nixpkgs-review",
                    [
                        "rev",
                        commit_pr1,
                        "--base-eval-cache-dir",
                        str(cache_dir),
                        *common_args,
                    ],
                )
            )
            assert eval_calls == [False, True]
            assert len(list(cache_dir.glob(f"*{CACHE_FILE_SUFFIX}"))) == 1

            # Warm cached run for pr2 sharing exact same branch_rev (HIT -> 1 eval only!)
            eval_calls.clear()
            cached_pr2 = Path(
                main(
                    "nixpkgs-review",
                    [
                        "rev",
                        commit_pr2,
                        "--base-eval-cache-dir",
                        str(cache_dir),
                        *common_args,
                    ],
                )
            )
            assert eval_calls == [True]

        assert (cached_pr2 / "report.md").read_text() == (
            uncached_pr2 / "report.md"
        ).read_text()
        assert (cached_pr2 / "report.json").read_text() == (
            uncached_pr2 / "report.json"
        ).read_text()
        helpers.assert_built(str(cached_pr1), "pkg1", "pkg2", "pkg3")
        helpers.assert_built(str(cached_pr2), "pkg1", "pkg2", "pkg3")

        # Changing --extra-nixpkgs-config MUST miss cache and build the new package count.
        eval_calls.clear()
        with patch(
            "nixpkgs_review.review.list_packages", side_effect=_counting_list_packages
        ):
            different_cfg = Path(
                main(
                    "nixpkgs-review",
                    [
                        "rev",
                        commit_pr2,
                        "--base-eval-cache-dir",
                        str(cache_dir),
                        "--remote",
                        str(nixpkgs.remote),
                        "--run",
                        "exit 0",
                        "--build-graph",
                        "nix",
                        "--extra-nixpkgs-config",
                        "{ pkgCount = 2; }",
                    ],
                )
            )
        assert eval_calls == [False, True]
        helpers.assert_built(str(different_cfg), "pkg1", "pkg2")

        # Advance upstream master (branch_rev changes!) -> MUST be a cache MISS!
        subprocess.run(["git", "checkout", "master"], check=True)
        nixpkgs.path.joinpath("unrelated.txt").write_text("upstream bump")
        subprocess.run(["git", "add", "unrelated.txt"], check=True)
        subprocess.run(["git", "commit", "-m", "advance master"], check=True)
        subprocess.run(["git", "push", str(nixpkgs.remote), "master"], check=True)

        eval_calls.clear()
        with patch(
            "nixpkgs_review.review.list_packages", side_effect=_counting_list_packages
        ):
            main(
                "nixpkgs-review",
                [
                    "rev",
                    commit_pr2,
                    "--base-eval-cache-dir",
                    str(cache_dir),
                    *common_args,
                ],
            )
        assert eval_calls == [False, True]
        assert len(list(cache_dir.glob(f"*{CACHE_FILE_SUFFIX}"))) == 3
        assert current_system() in helpers.load_report(str(cached_pr2))["systems"]


@patch("nixpkgs_review.http_requests.urlopen")
def test_end_to_end_pr_with_included_pr_caches_by_included_rev(
    mock_urlopen: MagicMock, helpers: Helpers
) -> None:
    """PR reviews with --include-pr hit cache only when base_rev + included_pr_revs match."""
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge, included_head = setup_repo_with_included_pr(nixpkgs)
        cache_dir = nixpkgs.path.parent / "pr-base-cache"
        main_pr = create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge)
        included_pr = create_mock_pr_response(
            pr_number=2, base_rev=base, head_rev=included_head, merge_rev=None
        )

        eval_calls: list[bool] = []

        def _counting_list_packages(
            build_config: BuildConfig,
            systems: set[System],
            *,
            check_meta: bool = False,
        ) -> dict[System, list[Package]]:
            eval_calls.append(check_meta)
            return real_list_packages(build_config, systems, check_meta=check_meta)

        def _run_pr() -> Path:
            mock_urlopen.side_effect = [
                mock_open(read_data=json.dumps(main_pr).encode())(),
                mock_open(read_data=create_mock_diff_content().encode())(),
                mock_open(read_data=json.dumps(included_pr).encode())(),
            ]
            return Path(
                main(
                    "nixpkgs-review",
                    [
                        "pr",
                        "1",
                        "--remote",
                        str(nixpkgs.remote),
                        "--eval",
                        "local",
                        "--run",
                        "exit 0",
                        "--build-graph",
                        "nix",
                        "--include-pr",
                        "2",
                        "--base-eval-cache-dir",
                        str(cache_dir),
                    ],
                )
            )

        with patch(
            "nixpkgs_review.review.list_packages", side_effect=_counting_list_packages
        ):
            first = _run_pr()
            assert eval_calls == [False, True]

            eval_calls.clear()
            second = _run_pr()
            assert eval_calls == [True]

        assert (first / "report.md").read_text() == (second / "report.md").read_text()
        assert (first / "report.json").read_text() == (
            second / "report.json"
        ).read_text()
        helpers.assert_built(str(second), "pkg1")
