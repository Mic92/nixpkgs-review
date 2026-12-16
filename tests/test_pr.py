from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from http.client import HTTPMessage
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, Mock, mock_open, patch
from urllib.error import HTTPError

import pytest

from nixpkgs_review.cli import main
from nixpkgs_review.utils import current_system, nix_nom_tool

if TYPE_CHECKING:
    from .conftest import Helpers, Nixpkgs


_ZERO_REV = "0000000000000000000000000000000000000000"


def create_mock_pr_response(
    pr_number: int = 1,
    *,
    base_rev: str = _ZERO_REV,
    head_rev: str = _ZERO_REV,
    merge_rev: str | None = _ZERO_REV,
) -> dict[str, Any]:
    """Create a mock GitHub PR response."""
    return {
        "number": pr_number,
        "head": {
            "ref": "example-branch",
            "sha": head_rev,
            "label": "user:example-branch",
        },
        "base": {"ref": "master", "sha": base_rev, "label": "NixOS:master"},
        "merge_commit_sha": merge_rev,
        "title": "Example PR",
        "html_url": f"https://github.com/NixOS/nixpkgs/pull/{pr_number}",
        "user": {"login": "test-user"},
        "state": "open",
        "body": "This is a test PR",
        "diff_url": f"https://github.com/NixOS/nixpkgs/pull/{pr_number}.diff",
        "draft": False,
    }


def create_mock_diff_content() -> str:
    """Create a mock diff content."""
    return """diff --git a/pkg1.txt b/pkg1.txt
new file mode 100644
index 0000000..1910281
--- /dev/null
+++ b/pkg1.txt
@@ -0,0 +1 @@
+foo"""


def setup_pr_mocks(
    mock_urlopen: MagicMock,
    pr_response: dict[str, Any],
    additional_mocks: list[Any] | None = None,
) -> None:
    """Set up standard mock responses for PR tests."""
    diff_content = create_mock_diff_content()

    mocks = [
        mock_open(read_data=json.dumps(pr_response).encode())(),
        mock_open(read_data=diff_content.encode())(),
    ]

    if additional_mocks:
        mocks.extend(additional_mocks)

    mock_urlopen.side_effect = mocks


def git_rev_parse(ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], check=True, capture_output=True, text=True
    ).stdout.strip()


def setup_repo(nixpkgs: Nixpkgs) -> tuple[str, str, str]:
    subprocess.run(["git", "checkout", "-b", "pull/1/head"], check=True)
    nixpkgs.path.joinpath("pkg1.txt").write_text("foo")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-m", "example-change"], check=True)
    subprocess.run(["git", "checkout", "-b", "pull/1/merge", "master"], check=True)
    subprocess.run(["git", "merge", "--no-ff", "pull/1/head"], check=True)
    subprocess.run(["git", "push", str(nixpkgs.remote), "pull/1/merge"], check=True)

    base = git_rev_parse("HEAD^1")
    head = git_rev_parse("HEAD^2")
    merge = git_rev_parse("HEAD")
    return base, head, merge


def setup_repo_with_included_pr(nixpkgs: Nixpkgs) -> tuple[str, str, str, str]:
    subprocess.run(["git", "checkout", "-b", "pull/2/head"], check=True)
    nixpkgs.path.joinpath("pkg2.txt").write_text("bar")
    subprocess.run(["git", "add", "pkg2.txt"], check=True)
    subprocess.run(["git", "commit", "-m", "included-change"], check=True)
    subprocess.run(["git", "push", str(nixpkgs.remote), "pull/2/head"], check=True)
    included_head = git_rev_parse("HEAD")

    subprocess.run(["git", "checkout", "-b", "pull/1/head", "master"], check=True)
    default_nix = nixpkgs.path.joinpath("default.nix")
    default_nix.write_text(
        default_nix.read_text().replace(
            "cat ${./pkg1.txt} > $out",
            "cat ${./pkg1.txt} ${./pkg2.txt} > $out",
        )
    )
    subprocess.run(["git", "add", "default.nix"], check=True)
    subprocess.run(["git", "commit", "-m", "main-change"], check=True)
    subprocess.run(["git", "checkout", "-b", "pull/1/merge", "master"], check=True)
    subprocess.run(["git", "merge", "--no-ff", "pull/1/head"], check=True)
    subprocess.run(["git", "push", str(nixpkgs.remote), "pull/1/merge"], check=True)

    base = git_rev_parse("HEAD^1")
    head = git_rev_parse("HEAD^2")
    merge = git_rev_parse("HEAD")
    return base, head, merge, included_head


@patch("nixpkgs_review.utils.shutil.which", return_value=None)
def test_default_to_nix_if_nom_not_found(mock_shutil: Mock) -> None:
    return_value = nix_nom_tool()
    assert return_value == "nix"
    mock_shutil.assert_called_once()


@pytest.mark.skipif(not shutil.which("nom"), reason="`nom` not found in PATH")
@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_local_eval(
    mock_urlopen: MagicMock, helpers: Helpers, capfd: pytest.CaptureFixture[Any]
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "1",
            ],
        )
        helpers.assert_built(path, "pkg1")
        captured = capfd.readouterr()
        assert "$ nom build" in captured.out


@patch("nixpkgs_review.http_requests.urlopen")
@patch("nixpkgs_review.cli.nix_nom_tool", return_value="nix")
def test_pr_local_eval_missing_nom(
    mock_tool: Mock,
    mock_urlopen: MagicMock,
    helpers: Helpers,
    capfd: pytest.CaptureFixture[Any],
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "1",
            ],
        )
        helpers.assert_built(path, "pkg1")
        mock_tool.assert_called_once()
        captured = capfd.readouterr()
        assert "$ nix build" in captured.out


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_local_eval_without_nom(
    mock_urlopen: MagicMock, helpers: Helpers, capfd: pytest.CaptureFixture[Any]
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "1",
                "--build-graph",
                "nix",
            ],
        )
        helpers.assert_built(path, "pkg1")
        captured = capfd.readouterr()
        assert "$ nix build" in captured.out


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_local_eval_without_merge_commit_sha(
    mock_urlopen: MagicMock, helpers: Helpers
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, _merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=None),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "1",
            ],
        )
        helpers.assert_built(path, "pkg1")


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_local_eval_with_included_prs(
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge, included_head = setup_repo_with_included_pr(nixpkgs)

        # Internal merge commits must not inherit the user's signing configuration.
        subprocess.run(
            [
                "git",
                "-C",
                str(nixpkgs.path),
                "config",
                "commit.gpgSign",
                "true",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(nixpkgs.path), "config", "gpg.program", "false"],
            check=True,
        )

        main_pr = create_mock_pr_response(
            base_rev=base,
            head_rev=head,
            merge_rev=merge,
        )
        included_pr = create_mock_pr_response(
            pr_number=2,
            base_rev=base,
            head_rev=included_head,
            merge_rev=None,
        )

        mock_urlopen.side_effect = [
            mock_open(read_data=json.dumps(main_pr).encode())(),
            mock_open(read_data=create_mock_diff_content().encode())(),
            mock_open(read_data=json.dumps(included_pr).encode())(),
        ]

        path = main(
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
                "--include-pr",
                "2",
            ],
        )
        helpers.assert_built(path, "pkg1")
        report = helpers.load_report(path)
        assert report["included_prs"] == [2]
        report_md = (Path(path) / "report.md").read_text()
        assert "Command: `nixpkgs-review pr 1 --include-pr 2`" in report_md


@pytest.mark.skipif(not shutil.which("bwrap"), reason="`bwrap` not found in PATH")
@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_local_eval_with_sandbox(mock_urlopen: MagicMock, helpers: Helpers) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--sandbox",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "1",
            ],
        )
        helpers.assert_built(path, "pkg1")


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_ofborg_eval(mock_urlopen: MagicMock, helpers: Helpers) -> None:
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)

        pr = json.loads(
            helpers.read_asset("test_pr_ofborg_eval/github-pull-37200.json")
        )
        pr["merge_commit_sha"] = merge
        pr["base"]["sha"] = base
        pr["head"]["sha"] = head

        # Set up mocks for ofborg eval
        additional_mocks = [
            mock_open(
                read_data=helpers.read_asset(
                    "test_pr_ofborg_eval/github-workflows-37200.json"
                ).encode()
            )(),
            mock_open(
                read_data=helpers.read_asset(
                    "test_pr_ofborg_eval/github-pull-37200-statuses.json"
                ).encode()
            )(),
            helpers.read_asset("test_pr_ofborg_eval/gist-37200.txt")
            .encode("utf-8")
            .split(b"\n"),
        ]

        # Use custom PR response from asset file
        mock_urlopen.side_effect = [
            mock_open(read_data=json.dumps(pr).encode())(),
            mock_open(read_data=create_mock_diff_content().encode())(),
            *additional_mocks,
        ]

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--run",
                "exit 0",
                "37200",
            ],
        )
        helpers.assert_built(path, "pkg1")


def _run_pr_with_github_action_eval(
    mock_urlopen: MagicMock, helpers: Helpers, nixpkgs: Nixpkgs, changed_paths: str
) -> str:
    base, head, merge = setup_repo(nixpkgs)

    pr = json.loads(
        helpers.read_asset("test_pr_github_action_eval/github-pull-363128.json")
    )
    pr["merge_commit_sha"] = merge
    pr["base"]["sha"] = base
    pr["head"]["sha"] = head

    # Create minimal fake zip archive that could have been generated by the `comparison` GH action.
    mock_zip = io.BytesIO()
    with zipfile.ZipFile(mock_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("changed-paths.json", changed_paths)
    mock_zip.seek(0)

    # Set up mocks for github action eval
    additional_mocks = [
        mock_open(
            read_data=helpers.read_asset(
                "test_pr_github_action_eval/github-workflows-363128.json"
            ).encode()
        )(),
        mock_open(
            read_data=helpers.read_asset(
                "test_pr_github_action_eval/github-artifacts-363128.json"
            ).encode()
        )(),
        mock_open(read_data=mock_zip.getvalue())(),
    ]

    # Use custom PR response from asset file
    mock_urlopen.side_effect = [
        mock_open(read_data=json.dumps(pr).encode())(),
        mock_open(read_data=create_mock_diff_content().encode())(),
        *additional_mocks,
    ]

    hdrs = HTTPMessage()
    hdrs.add_header("Location", "http://example.com")
    http_error = HTTPError(
        url="http://example.com",
        code=302,
        msg="Found",
        hdrs=hdrs,
        fp=None,
    )

    with patch("nixpkgs_review.github.no_redirect_opener.open", side_effect=http_error):
        return main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--run",
                "exit 0",
                "--additional-package",
                "bashInteractive",
                "363128",
            ],
        )


# Without a token nixpkgs-review silently falls back to local evaluation and
# the artifact code path is never exercised.
@patch.dict("os.environ", {"GITHUB_TOKEN": "foo"})
@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_github_action_eval(
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        path = _run_pr_with_github_action_eval(
            mock_urlopen,
            helpers,
            nixpkgs,
            helpers.read_asset(
                "test_pr_github_action_eval/comparison-changed-paths.json"
            ),
        )
        helpers.assert_built(path, "pkg1", "bashInteractive")
        # pkg2 is only listed in attrdiffByPlatform.removed
        report = helpers.load_report(path)
        non_existent = report["result"][current_system()]["non-existent"]
        assert [a["name"] for a in non_existent] == ["pkg2"]


@patch.dict("os.environ", {"GITHUB_TOKEN": "foo"})
@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_github_action_eval_without_rebuilds(
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    with helpers.nixpkgs() as nixpkgs:
        path = _run_pr_with_github_action_eval(
            mock_urlopen,
            helpers,
            nixpkgs,
            json.dumps({"rebuildsByPlatform": {}, "attrdiffByPlatform": {}}),
        )
        helpers.assert_built(path, "bashInteractive")


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_checkout_base_local_eval_dies(
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    """--checkout base with local eval (and no -p) should error out.

    Local evaluation compares base against itself, yielding zero rebuilds.
    """
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        with pytest.raises(SystemExit, match="1"):
            main(
                "nixpkgs-review",
                [
                    "pr",
                    "--remote",
                    str(nixpkgs.remote),
                    "--eval",
                    "local",
                    "--checkout",
                    "base",
                    "--run",
                    "exit 0",
                    "1",
                ],
            )


@patch("nixpkgs_review.http_requests.urlopen")
def test_pr_checkout_base_with_packages(
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    """--checkout base with -p should work: build specified packages on the base branch."""
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)
        setup_pr_mocks(
            mock_urlopen,
            create_mock_pr_response(base_rev=base, head_rev=head, merge_rev=merge),
        )

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--eval",
                "local",
                "--checkout",
                "base",
                "--run",
                "exit 0",
                "--package",
                "pkg1",
                "1",
            ],
        )
        helpers.assert_built(path, "pkg1")


@patch("nixpkgs_review.http_requests.urlopen")
@patch("nixpkgs_review.review.list_packages")
def test_pr_only_packages_does_not_trigger_an_eval(
    mock_eval: MagicMock,
    mock_urlopen: MagicMock,
    helpers: Helpers,
) -> None:
    mock_eval.side_effect = RuntimeError
    with helpers.nixpkgs() as nixpkgs:
        base, head, merge = setup_repo(nixpkgs)

        pr = json.loads(
            helpers.read_asset("test_pr_github_action_eval/github-pull-363128.json")
        )
        pr["merge_commit_sha"] = merge
        pr["base"]["sha"] = base
        pr["head"]["sha"] = head

        # Use custom PR response from asset file
        mock_urlopen.side_effect = [
            mock_open(read_data=json.dumps(pr).encode())(),
            mock_open(read_data=create_mock_diff_content().encode())(),
        ]

        path = main(
            "nixpkgs-review",
            [
                "pr",
                "--remote",
                str(nixpkgs.remote),
                "--run",
                "exit 0",
                "--package",
                "pkg1",
                "363128",
            ],
        )
        helpers.assert_built(path, "pkg1")
