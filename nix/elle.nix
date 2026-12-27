{ lib, writeShellScriptBin, fetchurl, jdk21 }:

let
  central = "https://repo.maven.apache.org/maven2";
  clojars = "https://repo.clojars.org";
  jar = repo: group: name: version: hash: fetchurl {
    url = "${repo}/${group}/${name}/${version}/${name}-${version}.jar";
    inherit hash;
  };

  # Runtime closure of elle:elle:0.2.8 and spootnik:unilog:0.7.32.
  # elle.txn requires unilog even though the POM lists it only for tests.
  jars = [
    (jar clojars "elle" "elle" "0.2.8" "sha256-L08qO1w5ZOARSdS0byVQ7RjUVRKrWjHxzIgfN9n0c5w=")
    (jar clojars "spootnik" "unilog" "0.7.32" "sha256-iQ1cDXvQdCc+uH/EYrn8ImLuuLbWwHhAuL9OKJ2fEC0=")
    (jar clojars "org/clj-commons" "slingshot" "0.13.0" "sha256-2a9/cm2jFmat1dKGCRxgQjNZD08ThOzI3jlqqLLHcVk=")
    (jar central "org/clojure" "clojure" "1.12.6" "sha256-IbV42ziajnSyhs55xKf4bsZB4m2IsS8Y1pAwkWsOGMo=")
    (jar clojars "dom-top" "dom-top" "1.0.11" "sha256-0hQB+/fF1NHlmxrCIJPHxwgUaiY/U1uHz9YHT1W6ZjM=")
    (jar clojars "hiccup" "hiccup" "2.0.0" "sha256-VoBRu8I82VXoSvOc6OYUQEwWZULGlC0db2S6Vb1yBTo=")
    (jar central "org/clojure" "tools.logging" "1.3.1" "sha256-E/uX6iRyBW6gZg1Pjoi09mSGws//OAuChZqzzTNZKTU=")
    (jar clojars "rhizome" "rhizome" "0.2.9" "sha256-gkgtlBejP/EBpVyxlt7FMp1YgO89xmBvVDv+K18FIUk=")
    (jar clojars "io/jepsen" "history" "0.1.9" "sha256-rPLio8cFk0R9HDve8iX4Z1z5EF6gTOB7cN0y488uknA=")
    (jar clojars "io/jepsen" "generator" "0.1.6" "sha256-OiEuYcPdaoyMmpdSearLtbcDqW9/ba9wZOAuWreqzaw=")
    (jar clojars "jepsen/txn" "jepsen.txn" "0.1.3" "sha256-zvcaWRy7fX098pzDMrsDkwzBiAIQT3RB1VGus29RCxs=")
    (jar central "net/logstash/logback" "logstash-logback-encoder" "7.4" "sha256-zZ8fQ2XVylD8WT8DY7BkMgiEdMg2NmwdX/dia5tBgr8=")
    (jar central "org/slf4j" "slf4j-api" "2.0.12" "sha256-p5UCuKvfvXIoRqJ2kSJqQIhoLW01ZU+bgOKpzKz37Uc=")
    (jar central "org/slf4j" "log4j-over-slf4j" "2.0.12" "sha256-YnHwfuq48UMh3N/tjR3pRYGY6qMyAXSSPR7zrOkEjvo=")
    (jar central "org/slf4j" "jul-to-slf4j" "2.0.12" "sha256-hPAoZMq4Zv+xlu0gIrG42mgupvs9ShYQaUKeg5HuKXk=")
    (jar central "org/slf4j" "jcl-over-slf4j" "2.0.12" "sha256-M3fxvZjvM+UrwptNbMqWBxXP+/GjmKOCSuhkhtsENC8=")
    (jar central "ch/qos/logback" "logback-classic" "1.5.0" "sha256-3eaG7TwLirusoi7/ySKXYl5IK0xTUenBBp5F53tF0K0=")
    (jar central "ch/qos/logback" "logback-core" "1.5.0" "sha256-i+meWdJSznlH3l+G52GV2caSJ23RwKP/f0lqkwgvfSw=")
    (jar central "com/fasterxml/jackson/core" "jackson-databind" "2.16.1" "sha256-uvio6+6PRe9ozdXi3Tkjs+KWwJN7luwLSAaqOjG8zR0=")
    (jar central "com/fasterxml/jackson/core" "jackson-annotations" "2.16.1" "sha256-pHMHceakld03k6Qs24zmvduWx34V9AyY/Y2aeuCecoY=")
    (jar central "com/fasterxml/jackson/core" "jackson-core" "2.16.1" "sha256-9fjvkGCeZP7ILrkI5JfcfYGy65g/5Qm4cCkqGTzeTfs=")
    (jar central "org/clojure" "spec.alpha" "0.5.238" "sha256-lM2ZtupjlkHzevSGCmQ7btOZ7lqL5dcXz/C2Y8jXUHc=")
    (jar central "org/clojure" "core.specs.alpha" "0.4.74" "sha256-63OsCM9JuoQMiLpnvu8RM2ylVDM9lAiAjXiUbg/rnds=")
    (jar clojars "riddley" "riddley" "0.2.2" "sha256-w42/qC4N7P1AYYXbD4gcODcF8fwe1rARphx4w9AWtnk=")
    (jar clojars "com/aphyr" "tesser.core" "1.0.10" "sha256-B9IYNeYLp0VmrRN928J11RWewb/O1IY8xB0DQ/ura/0=")
    (jar clojars "potemkin" "potemkin" "0.4.9" "sha256-U9qX8AtEu5NK9M6S3IANMeSlSKRJ3hKf1KdPLvZ5ljo=")
    (jar clojars "com/aphyr" "bifurcan-clj" "0.1.6" "sha256-wEWhTzkBHkCwj6iWAa/G/JeMn1DrjwkNrxhwaV0eUQc=")
    (jar clojars "slingshot" "slingshot" "0.12.2" "sha256-porCK/LqPNVM4023D9aYRNYx71SfZFDCeMMOb3nfY/M=")
    (jar clojars "fipp" "fipp" "0.6.29" "sha256-22eJoDXAE84RqZHrOBiILWjUf6ap7uRiey4NnhvvBfI=")
    (jar clojars "org/clj-commons" "primitive-math" "1.0.1" "sha256-pmeNg3Na6bCCY2qwZohx/PR/8kJQkgcAtno1Y2PldEE=")
    (jar central "org/clojure" "data.generators" "1.1.1" "sha256-fkIz9qx5x2wOPYgCU+KKdEiQ+ovge/KsTM0hasLg/ZY=")
    (jar clojars "interval-metrics" "interval-metrics" "1.0.1" "sha256-uDqvckLghF3zfuyvvIvGj1IjuM7XdVcyBiALEGOBV0c=")
    (jar clojars "com/aphyr" "bifurcan" "0.2.0-rc4" "sha256-YFpHtKg1cr0A8mAlENIXWCiL9QFQ/7/8Ly5qX4RUL8E=")
    (jar central "org/clojure" "core.rrb-vector" "0.1.2" "sha256-UfmOunss1C7jDzgmkl3N6HkRZ/dvcSMprlG4gkToE44=")
  ];
in
writeShellScriptBin "zerolith-elle" ''
  exec ${jdk21}/bin/java -Djava.awt.headless=true -XX:TieredStopAtLevel=1 -XX:ActiveProcessorCount=4 \
    -cp "${lib.concatStringsSep ":" jars}" clojure.main "$@"
''
