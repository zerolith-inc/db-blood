{
  description = "Zerolith DB verification environment";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      ormModules = pkgs.importNpmLock.buildNodeModules {
        npmRoot = ./formal/postgres/orm;
        inherit (pkgs) nodejs;
        derivationArgs.npmFlags = [ "--ignore-scripts" ];
      };
      ael = pkgs.stdenv.mkDerivation rec {
        pname = "ael";
        version = "0.3.0";
        src = pkgs.fetchurl {
          url = "https://github.com/0xff-ai/ael/releases/download/v${version}/ael-x86_64-unknown-linux-gnu.tar.gz";
          hash = "sha256-d/tQN5+JHzrjkjzRbb2dZLXajfy8Oxn8WFg6ySQMS0w=";
        };
        sourceRoot = ".";
        nativeBuildInputs = [ pkgs.autoPatchelfHook ];
        buildInputs = [ pkgs.stdenv.cc.cc.lib ];
        installPhase = "install -Dm755 ael $out/bin/ael";
      };
    in {
      packages.${system}.ael = ael;
      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          ael rustup lean4 tlaplus alloy6 postgresql_18 cargo-mutants cargo-fuzz
          (python3.withPackages (p: [ p.psycopg p.sqlalchemy p.alembic p.django ]))
          (ruby.withPackages (p: [ p.activerecord p.pg ]))
          nodejs prisma prisma-engines
          jq (pkgs.callPackage ./nix/verus.nix { })
          git curl cacert patchelf shellcheck actionlint
        ];
        ZDB_ORM_MODULES = "${ormModules}/node_modules";
        AEL_NO_DAEMON = "1";
        shellHook = ''
          export PATH="$PATH:''${CARGO_HOME:-$HOME/.cargo}/bin"
        '';
      };
    };
}
