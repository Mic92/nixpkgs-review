{ self, ... }:
{
  perSystem =
    { pkgs, lib, ... }:
    let
      hasDeno = lib.meta.availableOn pkgs.stdenv.hostPlatform pkgs.deno && !pkgs.deno.meta.broken;
      # shellcheck is written in Haskell, and GHC is not available everywhere
      hasShellcheck = lib.meta.availableOn pkgs.stdenv.buildPlatform pkgs.shellcheck.compiler;
      treefmt = pkgs.treefmt.withConfig {
        runtimeInputs = [
          pkgs.actionlint
          pkgs.deadnix
          pkgs.nixfmt-rs
          pkgs.ruff
          pkgs.shfmt
          pkgs.yamlfmt
          pkgs.mypy
        ]
        ++ lib.optional hasDeno pkgs.deno
        ++ lib.optional hasShellcheck pkgs.shellcheck;
        settings.excludes = [
          "tests/assets/*"
          "pyproject.toml"
        ];
        settings.formatter = {
          actionlint = {
            command = "actionlint";
            includes = [ ".github/workflows/*.yaml" ];
          };
          deadnix = {
            command = "deadnix";
            options = [ "--edit" ];
            includes = [ "*.nix" ];
          };
          nixfmt = {
            command = "nixfmt";
            includes = [ "*.nix" ];
          };
          ruff-check = {
            command = "ruff";
            options = [
              "check"
              "--fix"
            ];
            includes = [
              "*.py"
              "bin/nix-review"
              "bin/nixpkgs-review"
            ];
          };
          ruff-format = {
            command = "ruff";
            options = [ "format" ];
            includes = [
              "*.py"
              "bin/nix-review"
              "bin/nixpkgs-review"
            ];
          };
          shfmt = {
            command = "shfmt";
            options = [
              "-w"
              "-i"
              "2"
              "-s"
            ];
            includes = [
              "*.sh"
              "*.envrc"
            ];
          };
          yamlfmt = {
            command = "yamlfmt";
            includes = [
              "*.yaml"
              "*.yml"
            ];
          };
          mypy = {
            command = "sh";
            options = [
              "-euc"
              "PYTHONPATH=${pkgs.python3.pkgs.makePythonPath [ pkgs.python3.pkgs.pytest ]} exec mypy ."
            ];
            includes = [ "*.py" ];
          };
        }
        // lib.optionalAttrs hasDeno {
          deno = {
            command = "deno";
            options = [ "fmt" ];
            includes = [
              "*.json"
              "*.md"
              "*.yaml"
              "*.yml"
            ];
          };
        }
        // lib.optionalAttrs hasShellcheck {
          shellcheck = {
            command = "shellcheck";
            includes = [
              "*.sh"
              "*.envrc"
            ];
          };
        };
      };
    in
    {
      formatter = treefmt;
      checks.treefmt = treefmt.check self;
    };
}
