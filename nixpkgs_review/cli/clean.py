from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from nixpkgs_review.builddir import cache_base_directory
from nixpkgs_review.utils import die, info, warn

DURATION_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}
DURATION_REGEX = re.compile(r"(\d+)([smhdw])")


def duration_type(s: str) -> timedelta:
    """Parse a duration such as `30d`, `12h` or `2w`."""
    match = DURATION_REGEX.fullmatch(s)
    if match is None:
        msg = f"'{s}' is not a valid duration, expected a number followed by one of s, m, h, d, w (e.g. 30d)"
        raise argparse.ArgumentTypeError(msg)
    return int(match.group(1)) * DURATION_UNITS[match.group(2)]


def human_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def human_age(age: timedelta) -> str:
    for unit, label in (("w", "week"), ("d", "day"), ("h", "hour"), ("m", "minute")):
        amount = age // DURATION_UNITS[unit]
        if amount >= 1:
            return f"{amount} {label}{'' if amount == 1 else 's'}"
    return "less than a minute"


@dataclass(frozen=True)
class ReviewDirectory:
    path: Path
    age: timedelta
    size: int


def directory_size(path: Path) -> int:
    """Disk usage of a directory tree, without following symlinks."""
    total = path.lstat().st_blocks * 512
    for dirpath, dirnames, filenames in os.walk(path):
        for name in (*dirnames, *filenames):
            total += Path(dirpath, name).lstat().st_blocks * 512
    return total


def find_review_directories(
    root: Path, older_than: timedelta | None
) -> list[ReviewDirectory]:
    if not root.is_dir():
        return []
    now = time.time()
    reviews = []
    for path in sorted(root.iterdir()):
        if not path.is_dir() or path.is_symlink():
            continue
        age = timedelta(seconds=max(0.0, now - path.stat().st_mtime))
        if older_than is not None and age < older_than:
            continue
        reviews.append(ReviewDirectory(path, age, directory_size(path)))
    return reviews


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        die("Refusing to delete without confirmation, pass --yes to skip the prompt")
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def clean_command(args: argparse.Namespace) -> None:
    base = cache_base_directory()
    if base is None:
        die(
            "Could not determine the cache directory: none of NIXPKGS_REVIEW_CACHE_DIR, XDG_CACHE_HOME and HOME is set"
        )
    root = base / "nixpkgs-review"

    reviews = find_review_directories(root, args.older_than)
    if not reviews:
        info(f"Nothing to clean in {root}")
        return

    for review in reviews:
        print(f"{review.path.name}\t{human_age(review.age)}\t{human_size(review.size)}")
    summary = f"{len(reviews)} review director{'y' if len(reviews) == 1 else 'ies'} ({human_size(sum(r.size for r in reviews))}) in {root}"

    if args.dry_run:
        info(f"Would remove {summary}")
        return
    if not args.yes and not confirm(f"Remove {summary}?"):
        die("Aborted")

    failed = False
    for review in reviews:
        try:
            shutil.rmtree(review.path)
        except OSError as e:
            warn(f"Failed to remove {review.path}: {e}")
            failed = True
    if failed:
        sys.exit(1)
    info(f"Removed {summary}")
