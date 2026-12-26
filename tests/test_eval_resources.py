from __future__ import annotations

from unittest.mock import patch

import pytest

from nixpkgs_review.utils import default_eval_resources


@pytest.mark.parametrize(
    ("budget", "cpus", "expected"),
    [
        (0, 8, (1, 2048)),
        (4095, 8, (1, 4095)),
        (4096, 8, (2, 2048)),
        (5898, 8, (2, 2949)),
        (6143, 10, (2, 3071)),
        (6144, 10, (3, 2048)),
        (8192, 3, (2, 4096)),
        (131072, 96, (32, 2048)),
    ],
)
def test_automatic_workers(budget: int, cpus: int, expected: tuple[int, int]) -> None:
    with (
        patch("nixpkgs_review.utils.eval_memory_budget_mib", return_value=budget),
        patch("nixpkgs_review.utils.os.cpu_count", return_value=cpus),
    ):
        assert default_eval_resources(None, None) == expected


def test_explicit_settings() -> None:
    with (
        patch("nixpkgs_review.utils.eval_memory_budget_mib", return_value=5898),
        patch("nixpkgs_review.utils.os.cpu_count", return_value=8),
    ):
        assert default_eval_resources(None, 2048) == (2, 2048)
        assert default_eval_resources(2, None) == (2, 2949)
        assert default_eval_resources(3, 4096) == (3, 4096)
