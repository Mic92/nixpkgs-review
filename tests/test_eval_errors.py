from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from nixpkgs_review.allow import AllowedFeatures
from nixpkgs_review.cli import main
from nixpkgs_review.errors import NixpkgsReviewError
from nixpkgs_review.nix import BuildConfig, multi_system_eval
from nixpkgs_review.review import list_packages

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BuildConfig:
    exe = tmp_path / "nix-eval-jobs"
    exe.write_text('#!/bin/sh\nprintf "%s" "$EVAL_ROWS"\n')
    exe.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    return BuildConfig(allow=AllowedFeatures([]), nix_path="", nixpkgs_config=tmp_path)


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize(
    "failure",
    [
        ([], "root failed", False),
        (["aarch64-darwin"], "system failed", False),
        (
            ["aarch64-darwin", "pkg"],
            "evaluation exceeded the memory budget of 4096 MiB (workers * max-memory-size) even when run alone",
            False,
        ),
        (["aarch64-darwin", "pkg"], "stack overflow", True),
    ],
)
def test_incomplete_evaluation(
    config: BuildConfig,
    monkeypatch: pytest.MonkeyPatch,
    failure: tuple[list[str], str, bool],
    *,
    listing: bool,
) -> None:
    good = {
        "attrPath": ["x86_64-linux", "pkg"],
        "name": "pkg-1",
        "outputs": {"out": "/out"},
    }
    path, error, fatal = failure
    bad = {"attrPath": path, "error": error, "fatal": fatal}
    monkeypatch.setenv("EVAL_ROWS", json.dumps(good) + "\n" + json.dumps(bad) + "\n")
    systems = {"x86_64-linux", "aarch64-darwin"}
    if listing:
        with pytest.raises(NixpkgsReviewError) as exc:
            list_packages(config, systems)
    else:
        with pytest.raises(NixpkgsReviewError) as exc:
            multi_system_eval({s: {"pkg"} for s in systems}, config)
    assert error in str(exc.value)
    assert (".".join(path) or "<root>") in str(exc.value)


@pytest.mark.parametrize(
    "rows", ["", '{"attrPath":["x86_64-linux","alias"],"error":"unsupported"}\n']
)
def test_empty_or_skipped(
    config: BuildConfig, monkeypatch: pytest.MonkeyPatch, rows: str
) -> None:
    monkeypatch.setenv("EVAL_ROWS", rows)
    assert list_packages(config, {"x86_64-linux"}) == {"x86_64-linux": []}
    assert multi_system_eval({"x86_64-linux": set()}, config) == {"x86_64-linux": []}


@pytest.mark.parametrize("include_success", [False, True])
def test_failed_review_exits_without_posting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, include_success: bool
) -> None:
    monkeypatch.setenv("GITHUB_OAUTH_TOKEN", "fixture")
    monkeypatch.setenv("NIXPKGS_REVIEW_CACHE_DIR", str(tmp_path))
    prs = ["123", "456"] if include_success else ["123"]
    with (
        patch("nixpkgs_review.buildenv.find_nixpkgs_root", return_value=tmp_path),
        patch("nixpkgs_review.review.current_system", return_value="x86_64-linux"),
        patch(
            "nixpkgs_review.review.Review.build_pr",
            side_effect=[NixpkgsReviewError("system failed"), {}],
        ),
        patch("nixpkgs_review.github.GithubClient.comment_issue") as post,
        pytest.raises(SystemExit) as exc,
    ):
        main("nixpkgs-review", ["pr", *prs, "--no-shell", "--post-result"])
    assert exc.value.code == 1
    assert [call.args[0] for call in post.call_args_list] == (
        [456] if include_success else []
    )
    assert not (tmp_path / "nixpkgs-review/pr-123/report.md").exists()


def test_success_alongside_unsupported_alias(
    config: BuildConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = "x86_64-linux"
    good = {
        "attrPath": [system, "pkg"],
        "name": "pkg-1",
        "outputs": {"out": "/out"},
        "drvPath": "/pkg.drv",
        "extraValue": {"broken": False, "exists": True},
    }
    alias = {"attrPath": [system, "alias"], "error": "unsupported"}
    monkeypatch.setenv("EVAL_ROWS", json.dumps(alias) + "\n" + json.dumps(good) + "\n")
    assert [p.attr_path for p in list_packages(config, {system})[system]] == ["pkg"]
    result = multi_system_eval({system: {"pkg", "alias"}}, config)
    assert [attr.name for attr in result[system]] == ["pkg"]
