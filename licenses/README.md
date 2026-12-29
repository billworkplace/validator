# Licence texts and upstream notices

The files of the first table are copied unchanged from the sources listed
there (retrieved 2026-10-30; the GPL 3.0 and Apache 2.0 texts 2026-11-29; the
texts of the Mustang libraries and fonts 2026-12-29). The
files of the second table hold the standard text of the licence with the
copyright notices of the components. Keep upstream notices inside the original JARs, the veraPDF
installation and operating-system packages as well. This collection does not
relicense those components or certify completeness of the final image.

| File | Original source |
|---|---|
| `LICENSE-GPL-3.0.txt` (same text as `LICENSE`) | https://www.gnu.org/licenses/gpl-3.0.txt |
| `LICENSE-Apache-2.0.txt` | https://www.apache.org/licenses/LICENSE-2.0.txt |
| `LICENSE-MPL-2.0.txt` | https://www.mozilla.org/media/MPL/2.0/index.txt |
| `LICENSE-EUPL-1.2.txt` | https://raw.githubusercontent.com/ConnectingEurope/eInvoicing-EN16931/validation-1.3.16/LICENSE.txt |
| `LICENSE-GPL-2.0.txt` | https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt |
| `LICENSE-GPL-2.0-with-classpath-exception.txt` | https://raw.githubusercontent.com/openjdk/jdk17u/master/LICENSE |
| `LICENSE-EDL-1.0.txt` | https://raw.githubusercontent.com/eclipse-ee4j/jaxb-ri/master/LICENSE.md |
| `NOTICE-KoSIT-1.6.3.txt` | https://raw.githubusercontent.com/itplr-kosit/validator/v1.6.3/NOTICE |
| `NOTICE-XRechnung-2026-08-31.txt` | https://raw.githubusercontent.com/itplr-kosit/validator-configuration-xrechnung/v2026-08-31/NOTICE |
| `LICENSE-Mustang-2.27.0.txt` | https://raw.githubusercontent.com/ZUGFeRD/mustangproject/core-2.27.0/LICENSE |
| `LICENSE-EPL-2.0.txt` | https://raw.githubusercontent.com/spdx/license-list-data/main/text/EPL-2.0.txt |
| `LICENSE-OFL-1.1.txt` | https://raw.githubusercontent.com/spdx/license-list-data/main/text/OFL-1.1.txt |
| `LICENSE-logback-1.5.38.txt` | https://raw.githubusercontent.com/qos-ch/logback/v_1.5.38/LICENSE.txt |
| `LICENSE-Janino-3.1.12.txt` | https://raw.githubusercontent.com/janino-compiler/janino/v3.1.12/LICENSE |
| `LICENSE-dom4j.txt` | https://raw.githubusercontent.com/dom4j/dom4j/master/LICENSE |
| `LICENSE-SLF4J.txt` | https://raw.githubusercontent.com/qos-ch/slf4j/v_2.0.20/LICENSE.txt |

| File | Components | Original licence files |
|---|---|---|
| `LICENSE-BSD-3-Clause.txt` | Flask, Werkzeug, lxml; StAX Utilities (in the Mustang JAR) | in the Python packages of the image (`*.dist-info`); in the source files of StAX Utilities |
| `LICENSE-MIT.txt` | gunicorn | in the Python package of the image (`*.dist-info`) |

The OpenJDK text includes its Classpath Exception. That exception does not apply
to unrelated GPL components. The JAXB project's original EDL text starts with
its copyright notice rather than a licence title.

## Source code

A licence text is not the source code of a component. Where the source of
every component of the image is available, for exactly the shipped versions,
is listed in [SOURCES.md](../SOURCES.md).

The validator's GPLv3+ notice for veraPDF remains in effect. Including the
alternative MPL text is not a switch to MPL distribution and does not remove
the GPL obligations of other software in the image.
