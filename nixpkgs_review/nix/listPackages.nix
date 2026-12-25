# Enumerate all packages of <nixpkgs> for the given systems, for nix-eval-jobs.
# The first attribute path component is the system so several systems share
# one pool of eval workers.
{
  systems,
  # e.g. "pkgsCross.aarch64-multiplatform" or null
  pkgs ? null,
}:
let
  forSystem =
    system:
    let
      nixpkgs = import <nixpkgs> {
        inherit system;
        config = import (builtins.getEnv "NIXPKGS_CONFIG");
      };
      inherit (nixpkgs) lib;
      root = if pkgs == null then nixpkgs else lib.attrByPath (lib.splitString "." pkgs) { } nixpkgs;
    in
    lib.recurseIntoAttrs root;
in
builtins.listToAttrs (
  map (system: {
    name = system;
    value = {
      recurseForDerivations = true;
      packages = forSystem system;
      # nix-eval-jobs emits no rows for an empty package set. Give each
      # system its own row outside the package namespace so a missing
      # system can be distinguished from a valid empty one.
      present = builtins.derivation {
        inherit system;
        name = "nixpkgs-review-system";
        builder = "unused";
      };
    };
  }) systems
)
