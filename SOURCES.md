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
| EN 16931 validation artefacts (in the two configurations) | 1.3.16 | EUPL-1.2 | https://github.com/ConnectingEurope/eInvoicing-EN16931/tree/validation-1.3.16 |
| EN 16931 validation artefacts (inside the Mustang JAR) | 1.3.17 | EUPL-1.2 | https://github.com/ConnectingEurope/eInvoicing-EN16931/tree/validation-1.3.17 |
| Peppol BIS Billing 3.0 validator configuration | 3.0.21, commit f5d43f6656d6b202eca2edf7cd9180090c1f763b | Apache-2.0 | https://github.com/itplr-kosit/validator-configuration-bis/tree/f5d43f6656d6b202eca2edf7cd9180090c1f763b |
| Mustang CLI (libraries and fonts in its JAR: see below) | 2.27.0 | Apache-2.0 and the terms in `licenses/LICENSE-Mustang-2.27.0.txt` | https://github.com/ZUGFeRD/mustangproject/tree/core-2.27.0 |
| veraPDF Greenfield | 1.30.4 | GPL-3.0-or-later (chosen) or MPL-2.0 | tag `v1.30.4` of https://github.com/veraPDF/veraPDF-apps, https://github.com/veraPDF/veraPDF-library, https://github.com/veraPDF/veraPDF-validation, https://github.com/veraPDF/veraPDF-parser and https://github.com/veraPDF/veraPDF-validation-profiles |

The rule sets (XRechnung, EN 16931, Peppol BIS) are XSLT and Schematron
files: the files in `/opt/validator/scenarios/` are their source form.

### Libraries and fonts inside the JARs

The JARs are the unmodified files of their projects and bundle further
components. Those under a licence other than Apache-2.0:

| Component | In the JAR of | Version | Licence | Source |
|---|---|---|---|---|
| Saxon-HE | Mustang | 12.10 | MPL-2.0 | https://github.com/Saxonica/Saxon-HE/tree/SaxonHE12-10 |
| veraPDF libraries | Mustang | 1.30.4 | GPL-3.0-or-later (chosen) or MPL-2.0 | the veraPDF repositories above, tag `v1.30.4` |
| Rhino (used by Batik 1.20) | Mustang | 1.7.15.1 | MPL-2.0 | https://github.com/mozilla/rhino/tree/Rhino1_7_15_1_Release |
| logback | Mustang | 1.5.38 | EPL-2.0 (chosen) or LGPL-2.1 | https://github.com/qos-ch/logback/tree/v_1.5.38 |
| Eclipse JAXB runtime, Angus Activation, Jakarta APIs | Mustang, KoSIT | JAXB 4.0.2 (Mustang), 4.0.8 (KoSIT) | EDL-1.0 | https://github.com/eclipse-ee4j/jaxb-ri, https://github.com/eclipse-ee4j/angus-activation |
| Janino | Mustang | 3.1.12 | BSD-3-Clause | https://github.com/janino-compiler/janino/tree/v3.1.12 |
| dom4j | Mustang | 2.2.0 | dom4j licence (BSD style) | https://github.com/dom4j/dom4j/tree/version/2.2.0 |
| StAX Utilities | Mustang | 20070216 | BSD-3-Clause | https://repo1.maven.org/maven2/net/java/dev/stax-utils/stax-utils/20070216/ |
| SLF4J | Mustang, KoSIT | 2.0.20 (Mustang), 2.0.18 (KoSIT) | MIT | https://github.com/qos-ch/slf4j |
| GNU FreeFont (FreeSans) | Mustang | revision 1.344 of 2010-09-19 | GPL-3.0-or-later with font exception | https://savannah.gnu.org/projects/freefont/ |
| Source Sans Pro, Source Serif Pro | Mustang | 3.006, 3.001 | OFL-1.1 | https://github.com/adobe-fonts/source-sans, https://github.com/adobe-fonts/source-serif |
| Liberation Sans | Mustang | 2.1.5 | OFL-1.1 | https://github.com/liberationfonts/liberation-fonts/tree/2.1.5 |

The remaining libraries (among them Apache PDFBox, FOP, Batik and Commons,
Jackson, the ph-* libraries, Byte Buddy, cglib, XMLUnit, AssertJ and Jansi)
are under Apache-2.0. Each library that ships Maven metadata names its exact
version in the JAR under `META-INF/maven/<group>/<artifact>/pom.properties`;
the source archive of that version is on Maven Central.

## 3. Java runtime

| Component | Version | Licence | Source of exactly this version |
|---|---|---|---|
| Eclipse Temurin JRE (OpenJDK) | 17.0.21.1+2 | GPL-2.0 with Classpath Exception | https://github.com/adoptium/jdk17u/tree/jdk-17.0.21.1+2_adopt |

## 4. Python packages

Installed from PyPI exactly as pinned by version and hash in
`requirements.txt` (Flask, Werkzeug, Jinja2, MarkupSafe, itsdangerous, click,
blinker, lxml, gunicorn). They are under BSD, MIT or Apache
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
