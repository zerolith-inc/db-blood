{ stdenv, fetchurl, patchelf, lib }:

let
  version = "0.0.25";
  sources = {
    x86_64-linux = {
      archive = "blood-${version}-linux-x86_64.tar.gz";
      hash = "sha256-DF6Qh37aKhdFANvgLzezWwxedxp+YJGbPrQstRf9foQ=";
    };
    aarch64-linux = {
      archive = "blood-${version}-linux-arm64.tar.gz";
      hash = "sha256-aKDdCfQ4buijnEEghX4BX8lK+hgwypg0G7eg+ylLIkk=";
    };
    aarch64-darwin = {
      archive = "blood-${version}-macos-arm64.tar.gz";
      hash = "sha256-1IDxPIBaEagpKX/V3MnLDO9x+8u6yuh3Jd0+2qvb5WY=";
    };
  };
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
