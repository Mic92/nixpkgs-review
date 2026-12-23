from __future__ import annotations

from unittest.mock import patch

import pytest

from nixpkgs_review.report import _get_nix_log_args


@pytest.mark.parametrize(
    ("substituters", "expected"),
    [
        ("https://cache.nixos.org", ""),
        # Nix's own default has a trailing slash
        ("https://cache.nixos.org/", ""),
        ("https://cache.nixos.org/ https://cache.flakehub.com?priority=10", ""),
        (
            "http://localhost:5000 ssh-ng://builder file:///mnt/cache",
            "ssh-ng://builder file:///mnt/cache",
        ),
        ("", ""),
    ],
)
def test_http_substituters_are_not_queried_for_logs(
    substituters: str, expected: str
) -> None:
    with patch(
        "nixpkgs_review.report.get_nix_config",
        return_value={"substituters": substituters},
    ):
        assert _get_nix_log_args() == ["--option", "substituters", expected]


def test_no_log_args_when_nix_config_is_unavailable() -> None:
    with patch("nixpkgs_review.report.get_nix_config", return_value={}):
        assert _get_nix_log_args() == []
