{ stdenv, fetchurl, makeWrapper, jre_headless }:

stdenv.mkDerivation rec {
  pname = "apalache";
  version = "0.63.0";
  src = fetchurl {
    url = "https://github.com/apalache-mc/apalache/releases/download/v${version}/apalache-${version}.tgz";
    hash = "sha256-p1bpavJJvzPNdilmeklHLLJqyCJ8SFg9oTm0FINNWd8=";
  };

  nativeBuildInputs = [ makeWrapper ];
  installPhase = ''
    install -Dm644 lib/apalache.jar "$out/lib/apalache.jar"
    # The bundled Z3 JNI libraries need libstdc++ at runtime.
    makeWrapper ${jre_headless}/bin/java "$out/bin/apalache-mc" \
      --prefix LD_LIBRARY_PATH : "${stdenv.cc.cc.lib}/lib" \
      --add-flags "-Xmx2g -jar $out/lib/apalache.jar"
  '';
  meta.platforms = [ "x86_64-linux" ];
}
