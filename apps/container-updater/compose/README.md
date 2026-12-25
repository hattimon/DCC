# Docker Compose 5.8.1 security rebuild

DCC Container Updater and DCC Web build the upstream Compose CLI from revision
`60046ef6022f64924562cb01806aaee0353ea5a1`. The source archive is SHA-256
pinned in the Dockerfile and was compared file by file with the signed tag.
The tag object `d31fa8b4735c9ca2de339d1c4ce2f4091674837a` was verified with
the upstream maintainer's GitHub signing key
`SHA256:y5pWgCREs3BgUI9VMYvi8AqTpi/NEMwjss+CEfVeaQI`.
[Upstream Compose release](https://github.com/docker/compose/releases/tag/v5.8.1)

DCC uses the official Go 1.27.5 Linux archives with checksums pinned per
architecture. It updates `golang.org/x/net` from v0.60.0 to v0.64.0
(revision `65c284c7f939c05cc59a39ffb1ce2d420c74c273`). This raises
`golang.org/x/crypto` to v0.60.0 and `golang.org/x/text` to v0.44.0.
Go verifies new modules against its signed checksum database. The build checks
the resulting `go.mod` and `go.sum` against `go-lock.sha256` and compiles
offline using upstream's Linux build flags and CLI version. The upstream
Compose Go source is unchanged.
[Go downloads](https://go.dev/dl/) · [x/net checksum record](https://sum.golang.org/lookup/golang.org/x/net@v0.64.0)

The toolchain and dependency changes address CVE-2026-97044,
CVE-2026-97047, CVE-2026-97048, CVE-2026-97049 and CVE-2026-97050.
[Go IDNA advisory](https://pkg.go.dev/vuln/GO-2026-7051) ·
[Go ReverseProxy advisory](https://pkg.go.dev/vuln/GO-2026-7052) ·
[Go media type advisory](https://pkg.go.dev/vuln/GO-2026-7037) ·
[Go multipart advisory](https://pkg.go.dev/vuln/GO-2026-7039) ·
[Go JSON advisory](https://pkg.go.dev/vuln/GO-2026-7038)

Each runtime image contains the Compose binary, its SHA-256 and embedded Go
build information, the resolved module lock, and the notices for Compose,
Go and linked modules. They are under `/usr/local/share/doc/docker-compose`.
The GitHub Actions build attaches an SBOM and provenance to each platform
manifest and archives the build and audit evidence.
