{ stdenv
, fetchurl
, patchelf
, lib
, version ? "0.0.28"
, sources ? {
    x86_64-linux = {
      archive = "blood-${version}-linux-x86_64.tar.gz";
      hash = "sha256-ZyL0jsBAcBdZXAU5aCB3EyOFYHcQ8WV+N2aISmSDNls=";
    };
    aarch64-linux = {
      archive = "blood-${version}-linux-arm64.tar.gz";
      hash = "sha256-ZXYQ82osCwQUimUfLxMI9Y7zBOEfKZGkt+CtIgfbG84=";
    };
    aarch64-darwin = {
      archive = "blood-${version}-macos-arm64.tar.gz";
      hash = "sha256-ZwN/SxPW6OrP2fMg2sKgL59v45MmO+0G0CuigdstnuE=";
    };
  }
}:

let
  system = stdenv.hostPlatform.system;
  source = sources.${system} or (throw "Unsupported system for blood: ${system}");
in
stdenv.mkDerivation {
  pname = "blood";
  inherit version;
  src = fetchurl {
    url = "https://github.com/anomalyco/blood/releases/download/v${version}/${source.archive}";
    inherit (source) hash;
  };
  sourceRoot = ".";
  nativeBuildInputs = lib.optionals stdenv.hostPlatform.isLinux [ patchelf ];
  # Preserve the content-addressed standard library and prebuilt runtime.
  dontFixup = true;
  installPhase = ''
    mkdir -p "$out/bin"
    cp -r blood blood-dev std-store share "$out/bin/"
    ${lib.optionalString stdenv.hostPlatform.isLinux ''
      for bin in blood blood-dev; do
        chmod u+w "$out/bin/$bin"
        patchelf --set-interpreter "$(cat "$NIX_CC/nix-support/dynamic-linker")" "$out/bin/$bin"
      done
    ''}
    install -Dm644 LICENSE "$out/share/licenses/blood/LICENSE"
  '';
  meta.platforms = builtins.attrNames sources;
}
