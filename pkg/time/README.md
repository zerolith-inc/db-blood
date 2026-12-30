# Blood time

The two pure modules are unmodified from [Blood v0.0.28](https://github.com/anomalyco/blood/tree/c3b7430d145ebedb7248e0b92a86780d14c8c211/pkg/time).
Keep them at the workspace toolchain revision. The upstream package also includes
a filesystem loader and requires `.Fs` even for callers of `TimeZone.parse`.
The local manifest excludes that loader so the executor retains `caps: []`
and the Nix and portable builds need no package downloads or host zoneinfo.

Regenerate the embedded TZif bytes with `nix develop -c tools/zoneinfo` on
x86-64 Linux. Each file starts in December before the first supported year,
so the initial transition cannot affect a supported local time. The TZif
footer supplies the recurring rules after the last explicit transition.
