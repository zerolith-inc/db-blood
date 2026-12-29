{
  description = "Zerolith DB in Blood";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      blood = pkgs.callPackage ./nix/blood.nix { };
      # nixpkgs omits the SONAME symlink and postgres_deparse.h. Use the
      # static archive and its public headers from the same pinned source.
      pgQuery = pkgs.runCommand "libpg_query-static" { } ''
        mkdir -p $out/lib $out/include
        ln -s ${pkgs.libpg_query}/lib/libpg_query.a $out/lib/
        ln -s ${pkgs.libpg_query.src}/{pg_query,postgres_deparse}.h $out/include/
      '';
      # libpgcommon also defines symbols provided by libpg_query (including
      # palloc). Link just the pinned compressor, built as LLVM bitcode.
      pgPglz = pkgs.runCommand "postgres-pglz-static" { } ''
        mkdir -p $out/lib
        ln -s ${pkgs.postgresql_18.dev}/include $out/include
        ${pkgs.llvmPackages.llvm}/bin/llvm-ar x ${pkgs.postgresql_18.dev}/lib/libpgcommon.a pg_lzcompress.o
        ${pkgs.llvmPackages.llvm}/bin/llvm-ar rcs $out/lib/libpglz.a pg_lzcompress.o
      '';
      # Blood links native tests with Clang, the LLVM linker and GNU startup objects.
      bloodCC = pkgs.clang.override { bintools = pkgs.llvmPackages.bintools; };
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
      reviewShell = pkgs: pkgs.mkShell {
        packages = with pkgs; [
          git cacert codex coreutils
          (python3.withPackages (p: [
            (p.buildPythonPackage rec {
              pname = "openai-codex";
              version = codex.version;
              format = "wheel";
              src = fetchPypi {
                pname = "openai_codex";
                inherit version format;
                dist = "py3";
                python = "py3";
                hash = "sha256-tcIKWnHng+FUjDLjkfKEF5sieupcQsL7FJHdW85Gq7g=";
              };
              # Use the matching nixpkgs executable instead of a second bundled CLI.
              pythonRemoveDeps = [ "openai-codex-cli-bin" ];
              dependencies = [ p.pydantic p.packaging ];
              pythonImportsCheck = [ "openai_codex" ];
            })
          ]))
        ];
      };
    in {
      devShells.aarch64-darwin.review = reviewShell nixpkgs.legacyPackages.aarch64-darwin;
      packages.${system} = {
        inherit ael blood;
        default = pkgs.stdenv.mkDerivation {
          pname = "zerolith";
          version = "0.1.0";
          src = ./.;
          nativeBuildInputs = [ blood bloodCC ];
          buildInputs = [ pgQuery pgPglz pkgs.llhttp pkgs.curl pkgs.libxml2 ];
          BLOOD_CC = "${bloodCC}/bin/clang";
          NIX_CFLAGS_COMPILE = "-isystem ${pkgs.libxml2.dev}/include/libxml2";
          buildPhase = ''
            export HOME=$TMPDIR
            blood check
            blood build --release -o zerolith
            ./zerolith > visibility.tsv
            diff -u formal/vectors/visibility.tsv visibility.tsv
          '';
          installPhase = "install -Dm755 zerolith $out/bin/zerolith";
          meta.mainProgram = "zerolith";
        };
      };
      devShells.${system} = {
        default = pkgs.mkShell {
          packages = with pkgs; [
            ael blood bloodCC lean4 tlaplus alloy6 z3 postgresql_18 pgQuery pgPglz llhttp
            (python3.withPackages (p: [ p.hypothesis p.psycopg p.sqlalchemy p.alembic p.django p.pytest ]))
            (ruby.withPackages (p: [ p.activerecord p.pg ]))
            nodejs prisma prisma-engines
            jq
            (pkgs.callPackage ./nix/apalache.nix { })
            (pkgs.callPackage ./nix/elle.nix { })
            (pkgs.callPackage ./nix/sqlancer.nix { })
            git curl libxml2 rclone cacert patchelf shellcheck actionlint
          ];
          BLOOD_CC = "${bloodCC}/bin/clang";
          NIX_CFLAGS_COMPILE = "-isystem ${pkgs.libxml2.dev}/include/libxml2";
          ZDB_DJANGO_TESTS = "${pkgs.python3Packages.django.src}/tests";
          ZDB_PSYCOPG_TESTS = "${pkgs.python3Packages.psycopg.src}";
          ZDB_PG_TEST_BIN = "${pkgs.postgresql_18.dev}/lib/pgxs/src/test";
          ZDB_PG_REGRESS = "${pkgs.postgresql_18.src}/src/test/regress";
          ZDB_ORM_MODULES = "${ormModules}/node_modules";
          AEL_NO_DAEMON = "1";
        };
        models = pkgs.mkShell {
          packages = with pkgs; [
            lean4 tlaplus alloy6 z3
            (python3.withPackages (p: [ p.hypothesis ]))
            jq git cacert coreutils
          ];
        };
        review = reviewShell pkgs;
        rust-reference = pkgs.mkShell {
          packages = with pkgs; [
            rustup cargo-mutants cargo-fuzz jq git shellcheck
            (pkgs.callPackage ./verification/rust/verus.nix { })
          ];
          shellHook = ''
            export PATH="$PATH:''${CARGO_HOME:-$HOME/.cargo}/bin"
          '';
        };
      };
    };
}
