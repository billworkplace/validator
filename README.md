# Billworkplace E-Invoice Validator

A self-hosted Docker service that checks e-invoices with the KoSIT
validationtool (XRechnung, Peppol BIS), Mustangproject (ZUGFeRD / Factur-X)
and veraPDF (PDF/A). The [Billworkplace](https://billworkplace.de) WordPress
plugin can send documents to it for an additional technical check. You run
the service on your own server; nobody else receives your invoices.

Ein selbst betriebener Docker-Dienst, der E-Rechnungen mit dem
KoSIT-Validationtool, Mustangproject und veraPDF prüft. Du betreibst ihn auf
deinem eigenen Server.

## Install / Installieren

- Deutsch: [Handbuch, „Den Prüf-Container einrichten“](https://docs.billworkplace.de/#einvoice-validator-container)
- English: [Manual, “Setting up the validator container”](https://docs.billworkplace.de/en/#einvoice-validator-container)
- Technical reference, API and local build: [services/validator/README.md](services/validator/README.md)

The image is published as `ghcr.io/billworkplace/validator`; `compose.yaml`
pulls the version of the checkout.

## Licences and source code

- Service code of this repository: GPL-3.0-or-later, see [LICENSE](LICENSE).
- Included third-party tools and their licences: [NOTICE](services/validator/NOTICE)
  and [licence texts](services/validator/licenses/).
- Where the source code of every component of an image is available:
  [SOURCES.md](services/validator/SOURCES.md).

The validation tools are independent projects. This project is not affiliated
with, endorsed or certified by KoSIT, Mustangproject or the veraPDF
consortium. Please report problems with this container here first.
