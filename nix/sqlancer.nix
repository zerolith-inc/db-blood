{ lib, runCommand, fetchurl, jdk21_headless, makeWrapper }:

let
  maven = path: hash: fetchurl {
    url = "https://repo.maven.apache.org/maven2/${path}.jar";
    inherit hash;
  };
  version = "2.0.0";
  classpath = lib.concatStringsSep ":" [
    (fetchurl {
      url = "https://github.com/sqlancer/sqlancer/releases/download/v${version}/sqlancer-${version}.jar";
      hash = "sha256-MUZ4kFaMAgBJqJAQp4ln1aQE+kx8uIIufoCPfqORFUc=";
    })
    (maven "com/beust/jcommander/1.82/jcommander-1.82"
      "sha256-3urBV8jeaCKHjYXQx7yEZ6GcyEhNN3iPeATwOd3igLE=")
    jdbcClasspath
  ];
  jdbcClasspath = lib.concatStringsSep ":" [
    (maven "org/postgresql/postgresql/42.7.8/postgresql-42.7.8"
      "sha256-KjKp3LxC1npQrToN5e/RAsjSvkZyAEXyy9ZonxYKt8c=")
    (maven "com/kohlschutter/junixsocket/junixsocket-common/2.10.1/junixsocket-common-2.10.1"
      "sha256-GeX3YVrSKT81Mrw/mRsxOWwRYYNOidmmqgx975OcZyk=")
    (maven "com/kohlschutter/junixsocket/junixsocket-native-common/2.10.1/junixsocket-native-common-2.10.1"
      "sha256-ASbOC68c61de9ReAfU0rFLnzLwYYAgThLsc6tKdyVno=")
  ];
in
runCommand "sqlancer-postgres-${version}" {
  nativeBuildInputs = [ jdk21_headless makeWrapper ];
} ''
  mkdir -p "$out/classes"
  cp ${../formal/postgres/JdbcStartup.java} JdbcStartup.java
  javac -cp "${jdbcClasspath}" -d "$out/classes" JdbcStartup.java
  makeWrapper ${jdk21_headless}/bin/java "$out/bin/jdbc-startup" \
    --add-flags "-ea -Duser.timezone=UTC -cp $out/classes:${jdbcClasspath} JdbcStartup"

  cp ${./SqlancerCheck.java} SqlancerCheck.java
  javac -cp "${classpath}" -d "$out/classes" SqlancerCheck.java
  makeWrapper ${jdk21_headless}/bin/java "$out/bin/sqlancer-postgres" \
    --add-flags "-ea -Duser.timezone=UTC -cp $out/classes:${classpath} SqlancerCheck"

  cp ${../formal/postgres/JdbcPool.java} JdbcPool.java
  cp ${../formal/postgres/Metadata.java} Metadata.java
  javac -cp "${jdbcClasspath}" -d "$out/classes" JdbcPool.java Metadata.java
  makeWrapper ${jdk21_headless}/bin/java "$out/bin/jdbc-pool" \
    --add-flags "-ea -Duser.timezone=UTC -cp $out/classes:${jdbcClasspath} JdbcPool"
  makeWrapper ${jdk21_headless}/bin/java "$out/bin/jdbc-metadata" \
    --add-flags "-ea -Duser.timezone=UTC -cp $out/classes:${jdbcClasspath} Metadata"
''
