{
  description = "Zerolith DB in Blood";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { nixpkgs, ... }:
    let
      lib = nixpkgs.lib;
      supportedSystems = [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" ];
      forAllSystems = f: lib.genAttrs supportedSystems (system: f system nixpkgs.legacyPackages.${system});

      aelSources = {
        x86_64-linux = {
          archive = "ael-x86_64-unknown-linux-gnu.tar.gz";
          hash = "sha256-d/tQN5+JHzrjkjzRbb2dZLXajfy8Oxn8WFg6ySQMS0w=";
        };
        aarch64-linux = {
          archive = "ael-aarch64-unknown-linux-gnu.tar.gz";
          hash = "sha256-CUVt5fLeJWDNSWuFCQNEWAd+HbWrRY4Z7cZSpkPTjss=";
        };
        aarch64-darwin = {
          archive = "ael-aarch64-apple-darwin.tar.gz";
          hash = "sha256-KHBuXsQ3P6CaWLj/zYaDruWkriVDd5Mx7oQpWDcvoBY=";
        };
      };

      mkAel = system: pkgs:
        let
          version = "0.3.0";
          source = aelSources.${system};
        in
        pkgs.stdenv.mkDerivation {
          pname = "ael";
          inherit version;
          src = pkgs.fetchurl {
            url = "https://github.com/0xff-ai/ael/releases/download/v${version}/${source.archive}";
            inherit (source) hash;
          };
          sourceRoot = ".";
          nativeBuildInputs = lib.optionals pkgs.stdenv.hostPlatform.isLinux [ pkgs.autoPatchelfHook ];
          buildInputs = lib.optionals pkgs.stdenv.hostPlatform.isLinux [ pkgs.stdenv.cc.cc.lib ];
          installPhase = "install -Dm755 ael $out/bin/ael";
        };

      mkCommon = system: pkgs:
        let
          # Keep python3 -I entry points isolated from the checkout and PYTHONPATH.
          harness = pkgs.python3Packages.toPythonModule (pkgs.runCommand "verification-harness" { } ''
            mkdir -p "$out/${pkgs.python3.sitePackages}"
            ln -s ${./formal/postgres/harness} "$out/${pkgs.python3.sitePackages}/harness"
          '');
          blood = pkgs.callPackage ./nix/blood.nix { };
          # Allow base-revision evidence catalog queries against archived 0.0.25 trees
          # during the 0.0.25 -> 0.0.28 toolchain transition while running all candidate
          # builds and tests on Blood 0.0.28.
          blood025 = pkgs.callPackage ./nix/blood.nix {
            version = "0.0.25";
            sources = {
              x86_64-linux = {
                archive = "blood-0.0.25-linux-x86_64.tar.gz";
                hash = "sha256-DF6Qh37aKhdFANvgLzezWwxedxp+YJGbPrQstRf9foQ=";
              };
              aarch64-linux = {
                archive = "blood-0.0.25-linux-arm64.tar.gz";
                hash = "sha256-aKDdCfQ4buijnEEghX4BX8lK+hgwypg0G7eg+ylLIkk=";
              };
              aarch64-darwin = {
                archive = "blood-0.0.25-macos-arm64.tar.gz";
                hash = "sha256-1IDxPIBaEagpKX/V3MnLDO9x+8u6yuh3Jd0+2qvb5WY=";
              };
            };
          };
          bloodDev = pkgs.runCommand "blood-dev-${blood.version}" { } ''
            mkdir -p "$out/bin"
            ln -s "${blood}/bin/blood-dev" "$out/bin/blood-dev"
            ln -s "${blood}/bin/std-store" "$out/bin/std-store"
            ln -s "${blood}/bin/share" "$out/bin/share"
            ln -s "${blood}/share" "$out/share"
            cat > "$out/bin/blood" <<'EOF'
            #!${pkgs.runtimeShell}
            if [ -f workspace.blood ] && grep -Fq 'toolchain: "0.0.25"' workspace.blood; then
              exec "${blood025}/bin/blood" "$@"
            fi
            exec "${blood}/bin/blood" "$@"
            EOF
            chmod 0755 "$out/bin/blood"
          '';
          ael = mkAel system pkgs;
          # nixpkgs omits the SONAME symlink and postgres_deparse.h. Use the
          # static archive and its public headers from the same pinned source.
          pgQuery = pkgs.runCommand "libpg_query-static" { } ''
            mkdir -p $out/lib $out/include
            ln -s ${pkgs.libpg_query}/lib/libpg_query.a $out/lib/
            ln -s ${pkgs.libpg_query.src}/{pg_query,postgres_deparse}.h $out/include/
          '';
          # libpgcommon also defines symbols provided by libpg_query (including
          # palloc). Link just the pinned compressor as a native object so both
          # Nix and host toolchains can link libpglz.a.
          pgPglz = pkgs.runCommand "postgres-pglz-static" { } ''
            mkdir -p $out/lib $out/include
            ln -s ${pkgs.postgresql_18.dev}/include/* $out/include/
            ${pkgs.llvmPackages.llvm}/bin/llvm-ar x ${pkgs.postgresql_18.dev}/lib/libpgcommon.a pg_lzcompress.o
            if ${pkgs.llvmPackages.llvm}/bin/llvm-bcanalyzer pg_lzcompress.o >/dev/null 2>&1; then
              ${pkgs.llvmPackages.llvm}/bin/llc -filetype=obj -relocation-model=pic -O2 pg_lzcompress.o -o pg_lzcompress.native.o
              mv pg_lzcompress.native.o pg_lzcompress.o
            fi
            ${pkgs.llvmPackages.llvm}/bin/llvm-ar rcs $out/lib/libpglz.a pg_lzcompress.o
          '';
          # Blood links native tests with Clang; Linux uses the LLVM linker.
          bloodCC = if pkgs.stdenv.hostPlatform.isDarwin
            then pkgs.clang
            else pkgs.clang.override { bintools = pkgs.llvmPackages.bintools; };
          # Pre-fetched official Blood packages verified against package.lock so
          # Nix sandbox builds and dev/CI shells work completely offline.
          bloodPkgCache = pkgs.stdenv.mkDerivation {
            pname = "zerolith-blood-pkgs";
            version = blood.version;
            src = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.fileFilter (
                file: file.name == "workspace.blood" || file.name == "package.blood" || file.name == "package.lock"
              ) ./.;
            };
            nativeBuildInputs = [ blood pkgs.git pkgs.cacert ];
            outputHashAlgo = "sha256";
            outputHashMode = "recursive";
            outputHash = "sha256-ULwLJiCgbbCdS+zD1sfpLGiVA77e2G9sGkQiS0XgPKk=";
            buildPhase = ''
              export HOME=$TMPDIR
              export SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
              export BLOOD_PKG_CACHE=$out
              mkdir -p "$out"
              blood pkg fetch
              rm -rf "$out/git"
            '';
            dontInstall = true;
          };
          bloodPkgShellHook = ''
            if [ -z "''${BLOOD_PKG_CACHE:-}" ]; then
              _zdb_cache_root="''${XDG_CACHE_HOME:-$HOME/.cache}/zerolith-db/blood-pkgs"
              _zdb_cache="$_zdb_cache_root/$(basename "${bloodPkgCache}")"
              if [ ! -f "$_zdb_cache/.ready" ]; then
                if mkdir -p "$_zdb_cache_root" && _zdb_stage="$(mktemp -d "$_zdb_cache_root/.stage.XXXXXX")"; then
                  if cp -r "${bloodPkgCache}/." "$_zdb_stage/" && chmod -R u+w "$_zdb_stage" && : > "$_zdb_stage/.ready"; then
                    if [ -e "$_zdb_cache" ] && [ ! -f "$_zdb_cache/.ready" ]; then
                      rm -rf "$_zdb_cache"
                    fi
                    if [ -e "$_zdb_cache" ] || ! mv "$_zdb_stage" "$_zdb_cache" 2>/dev/null; then
                      rm -rf "$_zdb_stage"
                    fi
                  else
                    rm -rf "$_zdb_stage"
                  fi
                fi
              fi
              if [ -f "$_zdb_cache/.ready" ]; then
                export BLOOD_PKG_CACHE="$_zdb_cache"
              fi
              unset _zdb_cache_root _zdb_cache _zdb_stage
            fi
          '';
          zerolith = pkgs.stdenv.mkDerivation {
            pname = "zerolith";
            version = "0.1.0";
            src = ./.;
            nativeBuildInputs = [ blood bloodCC ];
            buildInputs = [ pgQuery pgPglz pkgs.llhttp pkgs.curl pkgs.openssl ];
            BLOOD_CC = "${bloodCC}/bin/clang";
            BLOOD_OFFLINE = "1";
            buildPhase = ''
              export HOME=$TMPDIR
              export BLOOD_PKG_CACHE="$TMPDIR/blood-pkgs"
              cp -r "${bloodPkgCache}" "$BLOOD_PKG_CACHE"
              chmod -R u+w "$BLOOD_PKG_CACHE"
              blood check
              blood build --release -o zerolith
              ./zerolith > visibility.tsv
              diff -u formal/vectors/visibility.tsv visibility.tsv
            '';
            installPhase = "install -Dm755 zerolith $out/bin/zerolith";
            meta = {
              mainProgram = "zerolith";
              platforms = supportedSystems;
            };
          };
          # Ubuntu 24.04 packages no llhttp library, so release binaries link it
          # statically instead of depending on a runtime host package.
          llhttpStatic = pkgs.llhttp.overrideAttrs (old: {
            outputs = [ "out" ];
            cmakeFlags = (old.cmakeFlags or [ ]) ++ [ "-DLLHTTP_BUILD_STATIC_LIBS=ON" "-DLLHTTP_BUILD_SHARED_LIBS=OFF" ];
          });
          # Compiler, offline Blood package cache and static C libraries for
          # portable release binary builds linked against the host OS toolchain,
          # libcurl and OpenSSL.
          releaseDeps = pkgs.symlinkJoin {
            name = "zerolith-release-deps";
            paths = [ blood pgQuery pgPglz llhttpStatic ];
            postBuild = ''
              mkdir -p "$out/share"
              ln -s "${bloodPkgCache}" "$out/share/blood-pkgs"
            '';
          };
        in
        {
          inherit ael blood bloodDev bloodPkgShellHook harness pgQuery pgPglz bloodCC zerolith releaseDeps;
        };

      mkContainer = pkgs: zerolith:
        pkgs.dockerTools.buildLayeredImage {
          name = "ghcr.io/zerolith-inc/db";
          tag = "latest";
          contents = [ zerolith pkgs.cacert pkgs.dockerTools.fakeNss ];
          extraCommands = ''
            mkdir -p var/lib/zerolith tmp
            chmod 0700 var/lib/zerolith
            chmod 1777 tmp
          '';
          config = {
            # M6 serves the local administrator on IPv4 loopback only; omit ExposedPorts
            # until TLS and bind-address configuration land.
            Entrypoint = [ "${zerolith}/bin/zerolith" ];
            Cmd = [ "start" "--data-dir" "/var/lib/zerolith" "--port" "5432" ];
            Volumes = { "/var/lib/zerolith" = { }; };
            Env = [
              "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
            Labels = {
              "org.opencontainers.image.title" = "Zerolith DB";
              "org.opencontainers.image.description" = "A self-hosted relational database written in Blood.";
              "org.opencontainers.image.url" = "https://github.com/zerolith-inc/db";
              "org.opencontainers.image.source" = "https://github.com/zerolith-inc/db";
              "org.opencontainers.image.licenses" = "FSL-1.1-ALv2";
            };
          };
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
      packages = forAllSystems (system: pkgs:
        let
          common = mkCommon system pkgs;
        in
        {
          inherit (common) ael blood;
          default = common.zerolith;
          release-deps = common.releaseDeps;
        }
        // lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          container = mkContainer pkgs common.zerolith;
        }
      );

      devShells = forAllSystems (system: pkgs:
        let
          common = mkCommon system pkgs;
          linuxX64Shells =
            let
              ormModules = pkgs.importNpmLock.buildNodeModules {
                npmRoot = ./formal/postgres/orm;
                inherit (pkgs) nodejs;
                derivationArgs.npmFlags = [ "--ignore-scripts" ];
              };
            in {
              default = pkgs.mkShell {
                packages = with pkgs; [
                  common.ael common.bloodDev common.bloodCC lean4 tlaplus alloy6 z3 postgresql_18
                  common.pgQuery common.pgPglz llhttp
                  (python3.withPackages (p: [ common.harness p.hypothesis p.psycopg p.sqlalchemy p.alembic p.django p.pytest ]))
                  (ruby.withPackages (p: [ p.activerecord p.pg ]))
                  nodejs prisma prisma-engines
                  jq
                  (pkgs.callPackage ./nix/apalache.nix { })
                  (pkgs.callPackage ./nix/elle.nix { })
                  (pkgs.callPackage ./nix/sqlancer.nix { })
                  git curl openssl rclone cacert patchelf shellcheck shfmt actionlint
                ];
                BLOOD_CC = "${common.bloodCC}/bin/clang";
                shellHook = common.bloodPkgShellHook;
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
                  (python3.withPackages (p: [ common.harness p.hypothesis ]))
                  jq git cacert coreutils
                ];
              };
              review = reviewShell pkgs;
              rust-reference = pkgs.mkShell {
                packages = with pkgs; [
                  rustup cargo-mutants cargo-fuzz jq git shellcheck cacert
                  common.blood common.bloodCC common.pgQuery common.pgPglz llhttp curl openssl postgresql_18
                  (python3.withPackages (p: [ common.harness p.psycopg ]))
                  (pkgs.callPackage ./verification/rust/verus.nix { })
                ];
                BLOOD_CC = "${common.bloodCC}/bin/clang";
                shellHook = ''
                  ${common.bloodPkgShellHook}
                  export PATH="$PATH:''${CARGO_HOME:-$HOME/.cargo}/bin"
                '';
              };
            };
          portableShells = {
            default = pkgs.mkShell {
              packages = with pkgs; [
                common.ael common.bloodDev common.bloodCC postgresql_18
                common.pgQuery common.pgPglz llhttp curl openssl git jq shfmt
                (python3.withPackages (p: [ common.harness p.psycopg ]))
              ];
              BLOOD_CC = "${common.bloodCC}/bin/clang";
              shellHook = common.bloodPkgShellHook;
              AEL_NO_DAEMON = "1";
            };
            review = reviewShell pkgs;
          };
        in
        if system == "x86_64-linux" then linuxX64Shells else portableShells
      );
    };
}
