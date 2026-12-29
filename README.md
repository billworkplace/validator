# Billworkplace E-Rechnungs-Validator

Docker-Dienst zum Selbstbetrieb, der E-Rechnungen für das WordPress-Plugin
Billworkplace mit KoSIT, Mustangproject und veraPDF prüft.
Einrichtung: [Handbuch](https://docs.billworkplace.de/#einvoice-validator-container)
([English](https://docs.billworkplace.de/en/#einvoice-validator-container)).
Image: `ghcr.io/billworkplace/validator`

## Licences and credits

The service code of this repository is licensed under GPL-3.0-or-later, see
[LICENSE](LICENSE).

The image includes the following third-party software, unmodified:

| Component | Licence |
|---|---|
| KoSIT validationtool, XRechnung and Peppol BIS validator configurations | Apache-2.0 |
| EN 16931 validation artefacts | EUPL-1.2 |
| Mustang CLI (Mustangproject) | Apache-2.0 |
| Libraries and fonts inside the Mustang JAR | MPL-2.0, GPL-3.0-or-later, EPL-2.0, EDL-1.0, OFL-1.1, BSD, MIT, Apache-2.0 |
| veraPDF Greenfield | GPL-3.0-or-later (alternatively MPL-2.0) |
| Saxon-HE, Eclipse JAXB (inside the KoSIT JAR) | MPL-2.0, EDL-1.0 |
| Eclipse Temurin (OpenJDK) | GPL-2.0 with Classpath Exception |
| Tesseract OCR | Apache-2.0 |
| poppler-utils | GPL-2.0-or-later |
| Flask, Werkzeug, lxml, gunicorn | BSD-3-Clause, MIT |

- Copyright notices per component: [NOTICE](NOTICE)
- Licence texts and original notices: [licenses/](licenses/README.md)
- Where the source code of every component is available: [SOURCES.md](SOURCES.md)

The validation tools are independent projects. This project is not affiliated
with, endorsed or certified by KoSIT, Mustangproject or the veraPDF consortium.
