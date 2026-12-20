from __future__ import annotations

import argparse
import os
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from nixpkgs_review.cli import main, parse_args
from nixpkgs_review.cli.clean import duration_type, find_review_directories

if TYPE_CHECKING:
    from pathlib import Path


DAY = 24 * 60 * 60


def make_review(root: Path, name: str, age_days: int) -> Path:
    review = root / "nixpkgs-review" / name
    review.mkdir(parents=True)
    (review / "report.md").write_text("report")
    (review / "result").symlink_to("/nix/store/does-not-exist")
    mtime = time.time() - age_days * DAY
    os.utime(review, (mtime, mtime))
    return review


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NIXPKGS_REVIEW_CACHE_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("90s", timedelta(seconds=90)),
        ("15m", timedelta(minutes=15)),
        ("12h", timedelta(hours=12)),
        ("30d", timedelta(days=30)),
        ("2w", timedelta(weeks=2)),
    ],
)
def test_duration_type(raw: str, expected: timedelta) -> None:
    assert duration_type(raw) == expected


@pytest.mark.parametrize("raw", ["", "30", "d", "1.5d", "-1d", "3 days", "1y"])
def test_duration_type_invalid(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        duration_type(raw)


def test_find_review_directories(cache: Path) -> None:
    make_review(cache, "pr-1", age_days=40)
    make_review(cache, "pr-2", age_days=2)
    (cache / "nixpkgs-review" / "stray-file").write_text("not a review")

    everything = find_review_directories(cache / "nixpkgs-review", None)
    assert [r.path.name for r in everything] == ["pr-1", "pr-2"]
    assert all(r.size > 0 for r in everything)

    old = find_review_directories(cache / "nixpkgs-review", timedelta(days=30))
    assert [r.path.name for r in old] == ["pr-1"]


def test_find_review_directories_without_cache(cache: Path) -> None:
    assert find_review_directories(cache / "nixpkgs-review", None) == []


def test_clean_dry_run_keeps_everything(
    cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = make_review(cache, "pr-1", age_days=40)
    recent = make_review(cache, "pr-2", age_days=2)

    main("nixpkgs-review", ["clean", "--dry-run", "--older-than", "30d"])

    out = capsys.readouterr().out
    assert "pr-1" in out
    assert "pr-2" not in out
    assert "Would remove 1 review directory" in out
    assert old.exists()
    assert recent.exists()


def test_clean_older_than_removes_only_old_reviews(cache: Path) -> None:
    old = make_review(cache, "pr-1", age_days=40)
    recent = make_review(cache, "pr-2", age_days=2)

    main("nixpkgs-review", ["clean", "--yes", "--older-than", "30d"])

    assert not old.exists()
    assert recent.exists()


def test_clean_without_filter_removes_all_reviews(cache: Path) -> None:
    reviews = [make_review(cache, f"pr-{i}", age_days=i) for i in range(3)]
    stray = cache / "nixpkgs-review" / "stray-file"
    stray.write_text("not a review")

    main("nixpkgs-review", ["clean", "--yes"])

    assert not any(review.exists() for review in reviews)
    assert stray.exists()


def test_clean_requires_confirmation_when_not_interactive(cache: Path) -> None:
    review = make_review(cache, "pr-1", age_days=40)

    with pytest.raises(SystemExit) as excinfo:
        main("nixpkgs-review", ["clean"])

    assert excinfo.value.code == 1
    assert review.exists()


def test_clean_prompts_and_removes_on_yes(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = make_review(cache, "pr-1", age_days=40)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")

    main("nixpkgs-review", ["clean"])

    assert not review.exists()


def test_clean_prompts_and_aborts_on_no(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = make_review(cache, "pr-1", age_days=40)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    with pytest.raises(SystemExit):
        main("nixpkgs-review", ["clean"])

    assert review.exists()


@pytest.mark.usefixtures("cache")
def test_clean_nothing_to_clean(capsys: pytest.CaptureFixture[str]) -> None:
    main("nixpkgs-review", ["clean", "--yes"])

    assert "Nothing to clean" in capsys.readouterr().out


def test_clean_flags_are_parsed() -> None:
    args = parse_args("nixpkgs-review", ["clean", "-n", "-y", "--older-than", "1w"])
    assert args.subcommand == "clean"
    assert args.dry_run
    assert args.yes
    assert args.older_than == timedelta(weeks=1)
