{ stdenv, fetchurl, unzip, autoPatchelfHook }:

stdenv.mkDerivation rec {
  pname = "verus";
  version = "0.2026.12.20.7c69201";
  src = fetchurl {
    url = "https://github.com/verus-lang/verus/releases/download/release/${version}/verus-${version}-x86-linux.zip";
    hash = "sha256-6trvF5I0Pnu4wiDWNBHSKNiYCF9aZrynnhV1TPRDs2U=";
  };

  nativeBuildInputs = [ unzip autoPatchelfHook ];
  buildInputs = [ stdenv.cc.cc.lib ];
  # The Verus launcher supplies the matching rustc driver via rustup.
  autoPatchelfIgnoreMissingDeps = [ "librustc_driver-*.so" ];
  dontStrip = true;

  installPhase = ''
    mkdir -p "$out"/{bin,libexec/verus}
    cp -r . "$out/libexec/verus"
    ln -s "$out/libexec/verus/verus" "$out/bin/verus"
  '';
  meta.platforms = [ "x86_64-linux" ];
}
