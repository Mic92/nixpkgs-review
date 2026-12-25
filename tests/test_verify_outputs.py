from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from nixpkgs_review.nix import Attr
from nixpkgs_review.report import Report
from nixpkgs_review.utils import PackageFilter

if TYPE_CHECKING:
    from .conftest import Helpers


def package(name: str, *paths: Path) -> Attr:
    return Attr(
        name=name,
        exists=True,
        broken=False,
        blacklisted=False,
        drv_path=Path(f"/nix/store/{name}.drv"),
        outputs=dict(zip(("out", "dev"), paths, strict=False)),
    )


def test_verify_once_per_store_and_cache_results() -> None:
    attrs = [package(f"pkg{i}", Path(f"/nix/store/out{i}")) for i in range(155)]
    extra = replace(attrs[0], store="local?root=/elsewhere")
    systems = {"x86_64-linux": attrs, "aarch64-linux": [extra]}
    with patch("subprocess.run") as run:
        run.return_value.returncode = 0
        assert Report(None, systems, PackageFilter()).succeeded()
        assert all(attr.was_build() for attr in attrs)
        assert Report(None, systems, PackageFilter()).succeeded()
    assert run.call_count == 2
    local, other = run.call_args_list
    assert local.args[0][-5:] == [
        "store",
        "verify",
        "--no-contents",
        "--no-trust",
        "--stdin",
    ]
    assert local.kwargs["input"].splitlines() == [
        f"/nix/store/out{i}" for i in range(155)
    ]
    assert other.args[0][3:5] == ["--store", extra.store]
    assert other.kwargs["input"] == "/nix/store/out0\n"


def test_no_verification_for_skipped_attrs() -> None:
    pkg = package("pkg", Path("/nix/store/out"))
    skipped = [
        replace(pkg, blacklisted=True),
        replace(pkg, broken=True, drv_path=None),
        replace(pkg, exists=False, drv_path=None),
    ]
    with patch("subprocess.run") as run:
        for attrs in [[], skipped]:
            Report(None, {"system": attrs}, PackageFilter())
        empty = [package("empty"), replace(pkg, outputs=None)]
        report = Report(None, {"system": empty}, PackageFilter())
        assert report.system_reports["system"].failed == empty
    run.assert_not_called()


@pytest.mark.parametrize("case", ["valid", "missing", "mixed"])
def test_verify_store_outputs(helpers: Helpers, case: str) -> None:
    with helpers.nixpkgs() as repo:
        valid = Path(
            subprocess.check_output(
                ["nix-store", "--add", repo.path / "pkg1.txt"], text=True
            ).strip()
        )
        missing = valid.with_name("0" * 32 + "-missing")
        first = package("first", missing if case == "missing" else valid)
        second = package(
            "second",
            missing if case == "missing" else valid,
            valid if case == "valid" else missing,
        )
        with patch("subprocess.run", wraps=subprocess.run) as run:
            report = Report(None, {"system": [first, second]}, PackageFilter())
            assert first.was_build() == (case != "missing")
            assert second.was_build() == (case == "valid")
            assert report.succeeded() == (case == "valid")
        assert run.call_count == (1 if case == "valid" else 3)


def test_single_failure_is_cached_without_retry() -> None:
    pkg = package("pkg", Path("/nix/store/missing"))
    with patch("subprocess.run") as run:
        run.return_value.returncode = 4
        report = Report(None, {"system": [pkg]}, PackageFilter())
        assert not report.succeeded()
        assert not pkg.was_build()
    run.assert_called_once()
