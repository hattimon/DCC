# Alpine runtime packages

Updater 1.2.1 uses the official Python 3.12.16 image on Alpine Linux 3.24.
The image uses musl. This removes glibc from the shipped runtime and addresses
the Grype findings CVE-2026-136270, CVE-2026-146837 and CVE-2026-146838.

The native build compiles BusyBox 1.37.0-r35 from the unmodified Alpine 3.24
package recipe. SQLite 3.54.1-r2 uses the Alpine 3.54.1-r1 recipe with one
change: the FTS5 module is not built. SQLite through 3.55.0 has heap overflows
in FTS5 (CVE-2026-154739 and CVE-2026-154740) and no fixed release. DCC does not
use FTS5. The image build fails if the installed SQLite contains it. DCC pins aports revision
`43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0` and both Git archive SHA-256 checksums. The archived files were compared with the official GitLab source at that revision.
The official Alpine distfiles mirror supplies the three source archives.
The Dockerfile pins their SHA-256 digests and the unchanged recipes verify
them again against their upstream SHA-512 digests. The recipes carry the distro
fixes, including CVE-2026-38753, CVE-2026-38754, CVE-2026-38755 and
CVE-2026-119586. A temporary build key signs the packages and apk verifies them
before installation.
[Alpine package recipes](https://gitlab.alpinelinux.org/alpine/aports/-/tree/43a6d7f3d80d5c76cab02ff2a22acd9fb89592f0/main) ·
[Alpine security database](https://secdb.alpinelinux.org/v3.24/main.json)

The accompanying archives and BusyBox license are included under
`/usr/local/share/doc/dcc-updater-runtime`. The pinned recipe records the
checksums and origin of the upstream SQLite source. Each release manifest
includes an SBOM, and GitHub Actions scans both resulting runtime images.
