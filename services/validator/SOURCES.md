# Source code of the software in this image

Applies to validator image version: see `VERSION` next to this file. The
image carries this file as `/opt/validator/SOURCES.md`.

This file names, for every component the image distributes, the exact version
and where its source code is available. The tools are taken over unmodified;
the only changes are the files of this repository (service code, Dockerfile
and configuration). Licence texts and original notices are in `licenses/`,
the overview in `NOTICE`.

## 1. Service code of this repository

| Part | Licence | Source |
|---|---|---|
| `app.py`, `Dockerfile`, Compose files, scripts, tests | GPL-3.0-or-later (`LICENSE`) | https://github.com/billworkplace/validator, at the tag `v<version>` of the image version |

## 2. Validation tools and rule sets

| Component | Version | Licence | Source of exactly this version |
|---|---|---|---|
| KoSIT validationtool | 1.6.3 | Apache-2.0 | https://github.com/itplr-kosit/validator/tree/v1.6.3 |
| Saxon-HE (inside the KoSIT JAR) | 12.9 | MPL-2.0 | https://github.com/Saxonica/Saxon-HE/tree/SaxonHE12-9 |
| Eclipse JAXB runtime (inside the KoSIT JAR) | 4.0.8 | EDL-1.0 | https://github.com/eclipse-ee4j/jaxb-ri |
| XRechnung validator configuration | 3.0.2, release 2026-08-31 | Apache-2.0 | https://github.com/itplr-kosit/validator-configuration-xrechnung/tree/v2026-08-31 |
| EN 16931 validation artefacts (in the configurations) | 1.3.16 | EUPL-1.2 | https://github.com/ConnectingEurope/eInvoicing-EN16931/tree/validation-1.3.16 |
| Peppol BIS Billing 3.0 validator configuration | commit cc3186a972e74dd5266f1dc3258be7f7aeb17328 | Apache-2.0 | https://github.com/itplr-kosit/validator-configuration-bis/tree/cc3186a972e74dd5266f1dc3258be7f7aeb17328 |
| Mustang CLI, with the libraries in its JAR | 2.26.0 | Apache-2.0 and the terms in `licenses/LICENSE-Mustang-2.26.0.txt` | https://github.com/ZUGFeRD/mustangproject/tree/core-2.26.0 |
| veraPDF Greenfield | 1.30.2 | GPL-3.0-or-later (chosen) or MPL-2.0 | tag `v1.30.2` of https://github.com/veraPDF/veraPDF-apps, https://github.com/veraPDF/veraPDF-library, https://github.com/veraPDF/veraPDF-validation, https://github.com/veraPDF/veraPDF-parser and https://github.com/veraPDF/veraPDF-validation-profiles |

The rule sets (XRechnung, EN 16931, Peppol BIS) are XSLT and Schematron
files: the files in `/opt/validator/scenarios/` are their source form.

## 3. Java runtime

| Component | Version | Licence | Source of exactly this version |
|---|---|---|---|
| Eclipse Temurin JRE (OpenJDK) | 17.0.19+10 | GPL-2.0 with Classpath Exception | https://github.com/adoptium/jdk17u/tree/jdk-17.0.19+10_adopt |

## 4. Python packages

Installed from PyPI exactly as pinned by version and hash in
`requirements.txt` (Flask, Werkzeug, Jinja2, MarkupSafe, itsdangerous, click,
blinker, lxml, gunicorn, packaging). They are under BSD, MIT or Apache
licences; the source distribution of each version is on its PyPI page,
`https://pypi.org/project/<name>/<version>/#files`.

## 5. Operating-system packages

The base image is Ubuntu 22.04 (jammy); the build adds Python, Tesseract with
the German and English models, poppler-utils and curl. The versions are fixed
when the image is built, so the build records them inside the image:

```bash
docker run --rm --entrypoint cat <image> /opt/validator/os-packages.tsv
```

Each line holds the binary package, its version, the source package and the
source version. The source of a package is published at

```text
https://launchpad.net/ubuntu/+source/<source package>/<source version>
```

The licence and copyright notice of every package is in the image at
`/usr/share/doc/<package>/copyright`.

## 6. Not part of this image

Caddy is pulled by `compose.yaml` as the unmodified official image from Docker
Hub; this project does not redistribute it.

## Getting the sources from the publisher

If one of the locations above is no longer reachable, the publisher of this
image provides the source of the affected component for the image versions it
distributes. Contact: https://github.com/billworkplace/validator/issues
