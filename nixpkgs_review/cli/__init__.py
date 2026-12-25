from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from re import Pattern
from shutil import which
from typing import TYPE_CHECKING, Any, cast

from nixpkgs_review.base_eval_cache import DEFAULT_MAX_ENTRIES
from nixpkgs_review.utils import nix_nom_tool

from .approve import approve_command
from .comments import show_comments
from .merge import merge_command
from .post_result import post_result_command
from .pr import pr_command
from .rev import rev_command
from .wip import wip_command

if TYPE_CHECKING:
    from nixpkgs_review.github import JSONType

argcomplete: Any = None
with contextlib.suppress(ImportError):
    import argcomplete as _argcomplete

    argcomplete = _argcomplete


def regex_type(s: str) -> Pattern[str]:
    try:
        return re.compile(s)
    except re.error as e:
        msg = f"'{s}' is not a valid regex: {e}"
        raise argparse.ArgumentTypeError(msg) from e


def json_type(
    s: str,
) -> JSONType:
    try:
        result: JSONType = json.loads(s)
    except json.JSONDecodeError as e:
        msg = f"'{s}' is not a valid JSON object: {e}"
        raise argparse.ArgumentTypeError(msg) from e
    else:
        return result


def non_negative_int_type(s: str) -> int:
    try:
        value = int(s)
    except ValueError as e:
        msg = f"'{s}' is not a valid integer"
        raise argparse.ArgumentTypeError(msg) from e
    if value < 0:
        msg = f"expected a non-negative integer, got {value}"
        raise argparse.ArgumentTypeError(msg)
    return value


def pr_flags(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    pr_parser = subparsers.add_parser("pr", help="review a pull request on nixpkgs")
    pr_parser.add_argument(
        "--eval",
        default="auto",
        choices=["auto", "github", "local", "ofborg"],  # ofborg is legacy
        help="Whether to use github's evaluation result. Defaults to auto. Auto will use github if a github token is provided",
    )
    checkout_help = (
        "What to source checkout when building: "
        "`merge` will merge the pull request into the target branch, "
        "while `commit` will checkout pull request as the user has committed it."
        "`base` will build the base (target) branch, for reference."
    )

    pr_parser.add_argument(
        "-c",
        "--checkout",
        default="merge",
        choices=["merge", "commit", "base"],
        help=checkout_help,
    )
    pr_parser.add_argument(
        "number",
        nargs="+",
        help="one or more nixpkgs pull request numbers (ranges are also supported)",
    )
    pr_parser.add_argument(
        "--post-result",
        action="store_true",
        help="Post the nixpkgs-review results as a PR comment",
    )
    pr_parser.add_argument(
        "--no-headers",
        action="store_true",
        help="Do not render the header in the markdown report",
    )
    pr_parser.add_argument(
        "--no-logs",
        action="store_true",
        help="Do not include build error log snippets in the markdown report",
    )
    pr_parser.add_argument(
        "--no-pr-info",
        action="store_true",
        help="Do not show pull request description and diff before building",
    )
    pr_parser.add_argument(
        "--pr-json",
        type=json_type,
        action="append",
        default=[],
        help="The pull request JSON data returned by the /repos/{owner}/{repo}/pulls/{pull_number} endpoint of the GitHub REST API. Useful if multiple nixpkgs-review instances should operate on the exact same PR commits. If used, needs to be specified separately for each PR.",
    )
    pr_parser.add_argument(
        "--include-pr",
        action="append",
        default=[],
        help="Additional pull request to merge into the reviewed worktree. Can be passed multiple times.",
    )
    pr_parser.set_defaults(func=pr_command)
    return pr_parser


def rev_flags(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    rev_parser = subparsers.add_parser(
        "rev", help="review a change in the local pull request repository"
    )
    rev_parser.add_argument(
        "-b", "--branch", default="master", help="branch to compare against with"
    )
    rev_parser.add_argument(
        "commit", help="commit/tag/ref/branch in your local git repository"
    )

    rev_parser.set_defaults(func=rev_command)
    return rev_parser


def wip_flags(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    wip_parser = subparsers.add_parser(
        "wip", help="review the uncommitted changes in the working tree"
    )

    wip_parser.add_argument(
        "-b", "--branch", default="master", help="branch to compare against with"
    )
    wip_parser.add_argument(
        "-s",
        "--staged",
        action="store_true",
        default=False,
        help="Whether to build staged changes",
    )

    wip_parser.set_defaults(func=wip_command)

    return wip_parser


class CommonFlag:
    def __init__(self, *args: str, **kwargs: Any) -> None:  # noqa: ANN401
        self.args = args
        self.kwargs = kwargs


def hub_config_path() -> Path:
    if raw_hub_path := os.environ.get("HUB_CONFIG"):
        return Path(raw_hub_path)
    raw_config_home = os.environ.get("XDG_CONFIG_HOME")
    config_home = Path(raw_config_home) if raw_config_home else Path.home() / ".config"
    return config_home / "hub"


def read_github_token() -> str | None:
    # for backwards compatibility we also accept GITHUB_OAUTH_TOKEN.
    if token := os.environ.get("GITHUB_OAUTH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return token
    token_cmds = []
    if cmd := os.environ.get("GITHUB_TOKEN_CMD"):
        token_cmds.append(cmd.split())
    if which("gh"):
        token_cmds.append(["gh", "auth", "token"])
    for token_cmd in token_cmds:
        r = subprocess.run(token_cmd, stdout=subprocess.PIPE, text=True, check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    return None


def common_flags() -> list[CommonFlag]:
    return [
        CommonFlag(
            "--allow",
            action="append",
            default=[],
            choices=["aliases", "ifd", "url-literals"],
            help="Allow features that are normally disabled, can be passed multiple times",
        ),
        CommonFlag(
            "--build-args", default="", help="arguments passed to nix when building"
        ),
        CommonFlag(
            "--no-shell",
            action="store_true",
            help="Only evaluate and build without executing nix-shell",
        ),
        CommonFlag(
            "--no-exit-status",
            action="store_true",
            help="Do not return a non-zero exit code if a package failed to build",
        ),
        CommonFlag(
            "--approve-pr",
            action="store_true",
            help="Approve PR on review success",
        ),
        CommonFlag(
            "--merge-pr",
            action="store_true",
            help="Merge PR on review success (must be used with --approve-pr)",
        ),
        CommonFlag(
            "-p",
            "--package",
            action="append",
            default=[],
            help="Package to build (can be passed multiple times)",
        ),
        CommonFlag(
            "-a",
            "--additional-package",
            action="append",
            default=[],
            help="Package to build in addition to those that have changed (can be passed multiple times)",
        ),
        CommonFlag(
            "--package-regex",
            action="append",
            default=[],
            type=regex_type,
            help="Regular expression that package attributes have to match (can be passed multiple times)",
        ),
        CommonFlag(
            "-r",
            "--remote",
            default="https://github.com/NixOS/nixpkgs",
            help="Name of the nixpkgs repo to review",
        ),
        CommonFlag(
            "--run",
            type=str,
            default="",
            help="Passed to nix-shell to run a command instead of an interactive nix-shell",
        ),
        CommonFlag(
            "--sandbox",
            action="store_true",
            help="Wraps nix-shell inside a sandbox (requires `bwrap` in PATH)",
        ),
        CommonFlag(
            "-P",
            "--skip-package",
            action="append",
            default=[],
            help="Packages to not build (can be passed multiple times)",
        ),
        CommonFlag(
            "--skip-package-regex",
            action="append",
            default=[],
            type=regex_type,
            help="Regular expression that package attributes have not to match (can be passed multiple times)",
        ),
        CommonFlag(
            "--systems",
            type=str,
            default="current",
            help="Nix 'systems' to evaluate and build packages for (e.g. 'all' or 'x86_64-linux aarch64-darwin')",
        ),
        CommonFlag(
            "--system",
            type=str,
            default="",
            help="[DEPRECATED] use `--systems` instead",
        ),
        CommonFlag(
            "--token",
            type=str,
            default=read_github_token(),
            help="Github access token (optional if request limit exceeds)",
        ),
        CommonFlag(
            "--build-graph",
            type=str,
            default=nix_nom_tool(),
            choices=["nix", "nom"],
            help='Build graph to print. Use either "nom" or "nix". Will default to "nom" if available',
        ),
        CommonFlag(
            "--print-result",
            action="store_true",
            help="Print the nixpkgs-review results to stdout",
        ),
        CommonFlag(
            "--extra-nixpkgs-config",
            type=str,
            default="{ }",
            help="Extra nixpkgs config to pass to `import <nixpkgs>`",
        ),
        CommonFlag(
            "--num-eval-workers",
            type=int,
            default=None,
            help="Number of parallel `nix-eval-jobs` workers. Defaults to as many as fit into "
            "60%% of the spare memory at --max-memory-size each, capped at the CPU count",
        ),
        CommonFlag(
            "--max-memory-size",
            type=int,
            default=None,
            help="Memory in MiB after which a `nix-eval-jobs` worker is restarted (workers can briefly exceed it). "
            "Defaults to 60%% of the spare memory split across the workers, clamped to 2048..4096",
        ),
        CommonFlag(
            "--pkgs",
            type=str,
            default=None,
            help="Alternative package set to use for building, e.g. pkgsMusl, pkgsStatic, or pkgsCross.aarch64-multiplatform",
        ),
        CommonFlag(
            "--option",
            dest="options",
            type=str,
            nargs=2,
            metavar=("NAME", "VALUE"),
            action="append",
            default=[],
            help="Set a Nix configuration option, e.g. --option cores 4 "
            "(can be passed multiple times). Passed through to the nix eval, build "
            "and shell invocations; see `man nix.conf` for available settings",
        ),
        CommonFlag(
            "--tests",
            action="store_true",
            help="Also build passthru.tests of the packages selected for building",
        ),
        CommonFlag(
            "--store",
            type=str,
            default=None,
            help="Nix store to build in, passed verbatim to nix as `--store` "
            "(e.g. `local?root=/tmp/review-store`)",
        ),
        CommonFlag(
            "--eval-store",
            type=str,
            default=None,
            help="Store for evaluation artifacts, passed verbatim to nix as "
            "`--eval-store` (e.g. `auto` to keep evaluation local with a remote --store)",
        ),
        CommonFlag(
            "--base-eval-cache",
            action="store_true",
            help="Reuse local base evaluations across reviews of the same revision "
            "(also NIXPKGS_REVIEW_BASE_EVAL_CACHE=1). Only enable for package sets "
            "independent of temporary paths and other ambient inputs.",
        ),
        CommonFlag(
            "--base-eval-cache-dir",
            type=Path,
            default=None,
            help="Enable the base evaluation cache and choose its directory "
            "(defaults to `$NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR` or "
            "`<cache-dir>/nixpkgs-review/base-eval-cache`)",
        ),
        CommonFlag(
            "--no-base-eval-cache",
            action="store_true",
            default=False,
            help="Disable reading and writing the base `list_packages` evaluation cache "
            "(also configurable via `NIXPKGS_REVIEW_NO_BASE_EVAL_CACHE=1`)",
        ),
        CommonFlag(
            "--base-eval-cache-max-entries",
            type=non_negative_int_type,
            default=None,
            help="Maximum number of cached base evaluations to retain via LRU eviction "
            f"(defaults to `$NIXPKGS_REVIEW_BASE_EVAL_CACHE_MAX_ENTRIES` or {DEFAULT_MAX_ENTRIES}; "
            "0 disables caching)",
        ),
    ]


def parse_args(command: str, args: list[str]) -> argparse.Namespace:
    main_parser = argparse.ArgumentParser(
        prog=command, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    subparsers = main_parser.add_subparsers(
        dest="subcommand",
        title="subcommands",
        description="valid subcommands",
        help="use --help on the additional subcommands",
    )
    subparsers.required = True

    post_result_parser = subparsers.add_parser(
        "post-result", help="post PR comments with results"
    )
    post_result_parser.set_defaults(func=post_result_command)

    approve_parser = subparsers.add_parser(
        "approve",
        help="Approve the current PR - meant to be used only inside a nixpkgs-review nix-shell",
    )
    approve_parser.set_defaults(func=approve_command)

    comments_parser = subparsers.add_parser(
        "comments",
        help="Show comments of the current PR - meant to be used only inside a nixpkgs-review nix-shell",
    )
    comments_parser.set_defaults(func=show_comments)

    merge_parser = subparsers.add_parser(
        "merge",
        help="Merge the current PR - meant to be used only inside a nixpkgs-review nix-shell",
    )
    merge_parser.set_defaults(func=merge_command)

    parsers = [
        approve_parser,
        comments_parser,
        merge_parser,
        post_result_parser,
        pr_flags(subparsers),
        rev_flags(subparsers),
        wip_flags(subparsers),
    ]

    common = common_flags()
    for parser in parsers:
        for flag in common:
            parser.add_argument(*flag.args, **flag.kwargs)

    try:
        version = metadata.version("nixpkgs_review")
    except metadata.PackageNotFoundError:
        version = "0.0.0"
    main_parser.add_argument(
        "--version",
        action="version",
        version=f"nixpkgs-review {version}",
    )

    if argcomplete:
        argcomplete.autocomplete(main_parser)

    if args == []:
        main_parser.print_help()
        sys.exit(2)

    return main_parser.parse_args(args)


def check_common_flags(args: argparse.Namespace) -> bool:
    if args.run == "":
        args.run = None
    elif args.no_shell:
        print("--no-shell and --run are mutually exclusive", file=sys.stderr)
        return False
    return True


def main(command: str, raw_args: list[str]) -> str:
    args = parse_args(command, raw_args)
    if not check_common_flags(args):
        sys.exit(1)
    return cast("str", args.func(args))
