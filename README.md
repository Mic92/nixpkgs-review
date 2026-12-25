# nixpkgs-review

![Build Status](https://github.com/Mic92/nixpkgs-review/workflows/Test/badge.svg)

Review pull-requests on https://github.com/NixOS/nixpkgs. nixpkgs-review
automatically builds packages changed in the pull requests.

## Features

- [ofborg](https://github.com/NixOS/ofborg) support: reuses evaluation output of
  CI to skip local evaluation, but also falls back if ofborg is not finished
- drops you into a shell with all packages that did not fail to build on `PATH`
- remote builder support
- allows to build a subset of packages (great for mass-rebuilds)
- allow to build nixos tests
- markdown reports
- GitHub integration:
  - post PR comments with results
  - approve or merge PRs (the last one requires maintainer permission)
  - show PR comments/reviews
- logs per built or failed package
- symlinks built packages to result directory for inspection

## Installation

`nixpkgs-review` is included in nixpkgs.

To use it without installing it, use:

```console
$ nix run 'nixpkgs#nixpkgs-review' -- pr <PR number>
```

To run it from the git repository:

```console
$ nix-build
$ ./result/bin/nixpkgs-review
```

### Development Environment

For IDEs:

```console
$ nix-build -A env -o .venv
```

or just use:

```console
./bin/nixpkgs-review
```

## Usage

First, change to your local nixpkgs repository directory, i.e.:

```console
cd ~/git/nixpkgs
```

If you've shallow cloned nixpkgs (`git clone --depth`), `nixpkgs-review` may be
unable to perform merges due to missing merge base commits. Reclone nixpkgs
without the `--depth` flag.

Note that your local checkout git will not be affected by `nixpkgs-review`,
since it will use [git-worktree](https://git-scm.com/docs/git-worktree) to
perform fast checkouts.

Then run `nixpkgs-review` by providing the pull request number…

```console
$ nixpkgs-review pr 37242
```

…or the full pull request URL:

```console
$ nixpkgs-review pr https://github.com/NixOS/nixpkgs/pull/37242
```

The output will then look as follows:

```console
$ git fetch --force https://github.com/NixOS/nixpkgs pull/37242/head:refs/nixpkgs-review/0
$ git worktree add /home/joerg/git/nixpkgs/.review/pr-37242 1cb9f643480612696de93fb2f2a2f3340d0e3156
Preparing /home/joerg/git/nixpkgs/.review/pr-37242 (identifier pr-37242)
Checking out files: 100% (14825/14825), done.
HEAD is now at 1cb9f643480 redis: 4.0.7 -> 4.0.8
Building in /tmp/nox-review-4ml2epyy: redis
$ nix-build --no-out-link --keep-going --max-jobs 4 --option build-use-sandbox true <nixpkgs> -A redis
/nix/store/jbp7m1gshmk8an8sb14glwijgw1chvvq-redis-4.0.8
$ nix-shell -p redis
[nix-shell:~/git/nixpkgs]$ /nix/store/jbp7m1gshmk8an8sb14glwijgw1chvvq-redis-4.0.8/bin/redis-cli --version
redis-cli 4.0.8
```

To review a local commit without pull request, use the following command:

```console
$ nixpkgs-review rev HEAD
```

Instead of `HEAD` a commit or branch can also be given.

To review uncommitted changes, use the following command:

```console
$ nixpkgs-review wip
```

Staged changes can be reviewed like this:

```console
$ nixpkgs-review wip --staged
```

If you'd like to post the `nixpkgs-review` results as a formatted PR comment,
pass the `--post-result` flag:

```console
$ nixpkgs-review pr --post-result 37242
```

If you'd like to exclude log snippets for failed builds, add the `--no-logs`
flag:

```console
$ nixpkgs-review pr --post-result --no-logs 37242
```

Instead of posting a PR comment, nixpkgs-review can also print the report to the
terminal using the `--print-result` flag. This flag will work for the `rev` and
`wip` command..

```console
$ nixpkgs-review pr --print-result 37242
```

Often, after reviewing a diff on a pull request, you may want to say "This diff
looks good to me, approve/merge it provided that there are no package build
failures". To do so, run the following subcommands from within the review shell
provided by nixpkgs-review.

```console
$ nixpkgs-review pr 37242
review-shell> nixpkgs-review approve
# Or, if you have maintainer access and would like to merge (provided no build failures):
review-shell> nixpkgs-review merge
# It is also possible to upload the result report from here
review-shell> nixpkgs-review post-result
# Review-comments can also be shown
review-shell> nixpkgs-review comments
```

## Optional tools

`nixpkgs-review` can integrate with several optional tools to enhance the user
experience:

### nix-output-monitor (nom)

`nixpkgs-review` will by default use
[nix-output-monitor](https://github.com/maralorn/nix-output-monitor) if found in
`$PATH`. This provides a more user-friendly build output with progress tracking
and cleaner formatting. If you have `nom` installed but don't want to use it,
you can pass `nix` to `--build-graph` to use `nix build` instead of `nom build`.

### glow

When [glow](https://github.com/charmbracelet/glow) is installed and available in
`$PATH`, `nixpkgs-review` will use it to render markdown content (such as PR
descriptions) with syntax highlighting and formatting in the terminal.

### delta

When [delta](https://github.com/dandavison/delta) is installed and available in
`$PATH`, `nixpkgs-review` will use it to display git diffs with enhanced
visualization, including side-by-side comparisons and syntax highlighting.

Some pull requests may require configuration for nixpkgs to test out. You can
use the `--extra-nixpkgs-config` flag to supply extra configuration for nixpkgs.

```console
$ nixpkgs-review pr 37242 --extra-nixpkgs-config '{ cudaSupport = true; }'
```

## Reusing local base evaluations

When several reviews share a base revision, opt in with `--base-eval-cache`
or `NIXPKGS_REVIEW_BASE_EVAL_CACHE=1`. Each review still evaluates the merged
tree. Concurrent reviews with the same key share one base evaluation.

```console
$ nixpkgs-review rev HEAD --base-eval-cache --no-shell
```

Use this only with a trusted cache directory and package sets whose outputs
are independent of temporary checkout paths, time and other untracked inputs.
The cache is off by default. It skips custom overlays and extra Nixpkgs
configuration outside a flat set of boolean, nonnegative integer or null
literals. Changes to effective Nix settings invalidate the cache.

If a local evaluation reports zero packages for a system, the reviewer
checks that system separately, even with caching disabled. If the second
listing finds packages, the review stops before using the empty result.

The cache keeps the 16 most recently used entries under
`nixpkgs-review/base-eval-cache` in the usual cache root. Setting
`--base-eval-cache-dir` or `NIXPKGS_REVIEW_BASE_EVAL_CACHE_DIR` also enables
caching. Set `--base-eval-cache-max-entries` or
`NIXPKGS_REVIEW_BASE_EVAL_CACHE_MAX_ENTRIES` to change the limit. A limit
of zero, `--no-base-eval-cache` or `NIXPKGS_REVIEW_NO_BASE_EVAL_CACHE=1`
disables caching even when a directory is set.

## Using nixpkgs-review in scripts or other programs

After building, `nixpkgs-review` will normally start your `$SHELL` with the
built packages on `PATH`, to allow for interactive testing. To use
`nixpkgs-review` non-interactively in scripts, use the `--no-shell` command,
which can allow for batch processing of multiple reviews or use in scripts/bots.

Example testing multiple unrelated PRs and posting the build results as PR
comments for later review:

```bash
for pr in 807{60..70}; do
    nixpkgs-review pr --no-shell --post-result $pr && echo "PR $pr succeeded" || echo "PR $pr failed"
done
```

`nixpkgs-review` also accepts a `--run` flag that allows to run a custom command
(via `bash -c`) in that environment instead of an interactive session:

```console
$ nixpkgs-review pr --run 'jq < report.json' --systems all 340297
# ...
{
  "checkout": "merge",
  "extra-nixpkgs-config": null,
  "pr": 340297,
  "result": {
    "aarch64-linux": {
      "blacklisted": [],
      "broken": [],
      "built": [
        "forecast"
      ],
      "failed": [],
      "non-existent": [],
      "tests": []
    },
    "x86_64-linux": {
      "blacklisted": [],
      "broken": [],
      "built": [
        "forecast"
      ],
      "failed": [],
      "non-existent": [],
      "tests": []
    }
  },
  "systems": [
    "x86_64-linux",
    "aarch64-linux"
  ]
}
```

## Review multiple pull requests at once

nixpkgs-review accept multiple pull request numbers at once:

```console
$ nixpkgs-review pr 94524 94494 94522 94493 94520
```

This will first evaluate & build all pull requests in serial. Then a review
shell will be opened for each of them after the previous shell has been closed.

Tip: Since it's hard to keep track of the numbers, for each opened shell the
corresponding pull request URL is shown.

## Remote builder

Nixpkgs-review will pass all arguments given in `--build-arg` to `nix-build`:

```console
$ nixpkgs-review pr --build-args="--builders 'ssh://joerg@10.243.29.170'" 37244
```

As an alternative, one can also specify remote builder as usual in
`/etc/nix/machines` or via the `nix.buildMachines` nixos options in
`configuration.nix`. This allows to parallelize builds across multiple machines.

## Setting arbitrary Nix options

Use `--option NAME VALUE` to pass any Nix configuration setting through to the
nix evaluation, build and shell invocations nixpkgs-review makes, the same way
`nix --option` works. It can be given multiple times:

```console
$ nixpkgs-review pr --option cores 4 --option sandbox false 37244
```

See `man nix.conf` for the full list of available settings.

## Cross compile, static, cuda

If you want to cross compile you can do that with the `--pkgs=` flag:

```console
$ nixpkgs-review pr --pkgs=pkgsCross.aarch64-multiplatform 37244
```

You can also compile with musl:

```console
$ nixpkgs-review pr --pkgs=pkgsMusl 37244
```

or statically

```console
$ nixpkgs-review pr --pkgs=pkgsStatic 37244
```

or with cuda

```console
$ nixpkgs-review pr --pkgs=pkgsCuda 37244
```

Keep in mind that not every package is cross compileable or can be compiled with
musl or statically. Please see
[Only building a subset of packages](#only-building-a-subset-of-packages) how to
limit which packages are build.

> **Note:** `pkgsMusl` and `pkgsStatic` do not support full evaluation. You must
> specify which packages to build with `--package`:
>
> ```console
> $ nixpkgs-review pr --pkgs=pkgsMusl --package hello 37244
> $ nixpkgs-review pr --pkgs=pkgsStatic --package hello --package curl 37244
> ```

## GitHub API token

**Nixpkgs-review** requires a GitHub token to use cached evaluation results from
GitHub and for certain commands (e.g., `post-result` or `merge`). Even for
read-only operations, GitHub returns 403 error messages if your IP exceeds the
rate limit for unauthenticated requests.

**Automatic Token Usage** Nixpkgs-review will automatically use a GitHub token
generated by [gh](https://cli.github.com/) (if installed). To set this up, run
`gh auth login` once to log in.

**Manual Token Creation** If you prefer to create a token manually, generate a
"Personal Access Token (Classic)" through GitHub's website. Refer to
[GitHub's documentation](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
for detailed instructions. For posting generated reports, ensure the token is
granted the `public_repo` scope.

**Supplying the Token** You can provide your token to Nixpkgs-review using
either the `GITHUB_TOKEN` / `GITHUB_TOKEN_CMD` environment variable or the
`--token` parameter of the `pr` subcommand. Examples:

```console
$ GITHUB_TOKEN=ghp_WAI7vpi9wVHbxPOA185NwWvaMawDuCnMGc3E nixpkgs-review pr 37244 --post-result
$ GITHUB_TOKEN_CMD="pass github-token" nixpkgs-review pr 37244 --post-result
$ nixpkgs-review pr 37244 --token ghp_WAI7vpi9wVHbxPOA185NwWvaMawDuCnMGc3E --post-result
```

## Checkout strategy (recommend for r-ryantm + cachix)

By default, `nixpkgs-review pr` will merge the pull request into the pull
request's target branch (most commonly master). However, at times
mass-rebuilding commits have been applied in the target branch, but not yet
built by hydra. Often those are not relevant for the current review, but will
significantly increase the local build time. For this case, the `--checkout`
option can be specified to override the default behavior (`merge`). By setting
its value to `commit`, `nixpkgs-review` will checkout the user's pull request
branch without merging it:

```console
$ nixpkgs-review pr --checkout commit 44534
```

## Only building a subset of packages

To build only certain packages, use the `--package` (or `-p`) flag.

```console
$ nixpkgs-review pr -p openjpeg -p ImageMagick 49262
```

There is also the `--package-regex` option that takes a regular expression to
match against the attribute name.

```console
# build only linux kernels but not the packages
$ nixpkgs-review pr --package-regex 'linux_' 51292
```

To skip building certain packages, use the `--skip-package` (or `-P`) flag.

```console
$ nixpkgs-review pr -P ImageMagick 49262
```

There is also the `--skip-package-regex` option that takes a regular expression
to match against the attribute name. Unlike the `--package-regex` option, a full
match is required, which means you probably want to work with `.*` or `\w+`.

```console
# skip building linux kernels but not the packages
$ nixpkgs-review pr --skip-package-regex 'linux_.*' 51292
```

`-p`, `-P`, `--package-regex` and `--skip-package-regex` can be used together,
in which case the matching packages will be merged.

Full documentation for regex matching syntax can be found
[here](https://docs.python.org/3/library/re.html#regular-expression-syntax).

## Running tests

NixOS tests can be run by using the `--package` feature and our `nixosTests`
attribute set:

```console
$ nixpkgs-review pr -p nixosTests.ferm 47077
```

With `--tests`, the `passthru.tests` of every package that is going to be built
are built as well and listed under "tests" in the report. They honour
`--skip-package`/`--skip-package-regex`, e.g. `-P 'netbird\.tests\..*'`.

## Ignoring ofborg evaluations

By default, nixpkgs-review will use ofborg's evaluation result if available to
figure out what packages need to be rebuilt. This can be turned off using
`--eval local`, which is useful if ofborg's evaluation result is outdated. Even
if using `--eval ofborg`, nixpkgs-review will fall back to local evaluation if
ofborg's result is not (yet) available.

## Review changes in personal forks

Both the `rev` and the `wip` subcommand support a `--remote` argument to
overwrite the upstream repository URL (defaults to
`https://github.com/NixOS/nixpkgs`). The following example will use
`mayflower`'s nixpkgs fork to fetch the branch where the changes will be merged
into:

```console
$ nixpkgs-review --remote https://github.com/mayflower/nixpkgs wip
```

Note that this has been not yet implemented for pull requests, i.e., `pr`
subcommand.

## Review changes for other operating systems/architectures

The `--systems` flag allows setting a system different from the current one.
Binaries for a foreign architecture/operating system will be on `PATH` in the
review shell but naturally won't run unless you have binfmt emulation set up.

By default, `nixpkgs-review` targets only the current system
(`--systems current`). You can also explicitly provide one or several systems to
target (`--systems "x86_64-linux aarch64-darwin"`). We also provide aliases for
the flag, which can also be mixed with the system names.

| Alias                                                | Transforms to                                             |
| ---------------------------------------------------- | --------------------------------------------------------- |
| `current`                                            | Your current system                                       |
| `all`                                                | `aarch64-darwin aarch64-linux x86_64-darwin x86_64-linux` |
| `linux`                                              | `aarch64-linux x86_64-linux`                              |
| `darwin`, `macos`                                    | `aarch64-darwin x86_64-darwin`                            |
| `x64`, `x86`, `x86_64`, `x86-64`, `x64_86`, `x64-86` | `x86_64-darwin x86_64-linux`                              |
| `aarch64`, `arm64`                                   | `aarch64-darwin aarch64-linux`                            |

Ensure that your system is capable of building for the specified architectures,
either locally or through the remote builder protocol.

```console
$ nixpkgs-review pr --systems aarch64-linux 98734
```

## Review changes with additional PRs included

Sometimes a pull request depends on changes in another pull request to pass. To
merge additional pull requests when reviewing a pull request, use the
`--include-pr` flag multiple times:

```console
$ nixpkgs-review pr 12345 --include-pr 67890 --include-pr 98734
```

## Review changes inside sandbox [EXPERIMENTAL]

The `--sandbox` flag setups a sandbox using
[bubblewrap](https://github.com/containers/bubblewrap). This is the same tool
used by Flatpak and OSTree, and offers an unprivileged sandbox based on user
namespaces.

Keep in mind that `--sandbox` flag is not necessary tuned for privacy or
security. Instead, it uses a pretty lax sandbox where it is possible to leak
data sensitive by environment variables or stateful filesystems (like `/run`).
The reason for this is because many packages would break otherwise, and this
would make this flag useless for review purposes.

The objective of `--sandbox` is to protect your system against accidental
modification and to offer a clean(ish) system state where packages can be
tested. For example, it mounts a `tmpfs` in-place of your `HOME` directory,
avoiding situations where a dirty configuration on your `HOME` directory can
lead to a broken package during testing. It also protects your `HOME` and system
against undesired files created during package testing.

This flag is still in an experimental stage. Please note that it isn't
exhaustive tested against nixpkgs, so some packages may break under it. Before
disapproving a PR because the program is broken under the sandbox, try without
this flag first to make sure that the issue is not the sandbox. If the issue is
caused because of the sandbox, please open an issue including the PR number in
nixpkgs so we can try to fix this issue.

```console
$ nix-shell -p bubblewrap # or install it using NixOS/Home-Manager/etc.
$ nixpkgs-review pr --sandbox 98734
```

## Run tests

To run tests use:

```console
$ pytest
```

To format the code, use:

```console
$ nix fmt
```

## Maintainers

The following persons have commit access to this repo:

- [Artturin](https://github.com/Artturin)
- [figsoda](https://github.com/figsoda)
- [GaetanLepage](https://github.com/GaetanLepage)
- [Mic92](https://github.com/Mic92)
- [SuperSandro2000](https://github.com/SuperSandro2000)
- [wolfgangwalther](https://github.com/wolfgangwalther)
