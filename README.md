# Billworkplace E-Invoice Validator (Docker)

Self-hosted Docker service for the validation mode **Docker (remote, own
infrastructure)** of the card **External validators** (badge "E-invoice
validators") on **Settings → E-Invoice**
(`?page=bwp-settings&tab=einvoice`). These settings are part of the free
Billworkplace plugin; Billworkplace PRO uses the same connection for incoming
receipts. The container runs on your own infrastructure:
Billworkplace receives no invoice data. Uploaded XML/PDF files only exist in a
per-request directory below `/tmp/bwp-validator` and are deleted before the HTTP
response is returned.

The production target is `linux/amd64`, including a Hetzner CX23 with 2 vCPU,
4 GB RAM and 40 GB SSD. Conservative defaults allow one validation at a time,
limit uploads to 20 MB and cap each external validator process at 180 seconds in the production Compose stack.

## Start here

- **Use WordPress:** create documents and XML without installing these external
  validators. They add reference validation; an unavailable check is not a pass.
- **Recommended setup:** run the published image with Docker Compose. Follow
  the manual, [German](https://docs.billworkplace.de/#einvoice-validator-container) or
  [English](https://docs.billworkplace.de/en/#einvoice-validator-container). Generate a private random secret
  for this installation; the template deliberately contains no default key.
- **Connect it to the plugin:** enter only its URL and bearer token in
  **Billworkplace → Settings → E-Invoice**. The Dockerfile is run by Docker
  outside WordPress; it is not uploaded as a plugin.

This is a self-hosted service, not a Billworkplace-hosted validation
subscription.

The Dockerfile and [local build](#build-the-validator-locally) remain an
additional option for users who want to inspect or customise the service.

## Validation stages

| Stage | Tool | Scope |
|---|---|---|
| `kosit_schematron` | KoSIT validationtool | XRechnung 3.x, EN 16931 XML and Peppol BIS Billing 3.0 XML |
| `mustang_zugferd` | Mustang CLI | ZUGFeRD / Factur-X XML and hybrid PDFs |
| `pdfa3b` | veraPDF Greenfield | PDF/A-3b conformance for PDF uploads |

Peppol XML is detected through its `CustomizationID` / `ProfileID` and routed to
its own KoSIT configuration. Callers can also explicitly send
`scenario=peppol-bis`. PDF uploads skip KoSIT because KoSIT validates XML;
Mustang extracts and validates hybrid-PDF invoice XML before veraPDF checks
PDF/A-3b.

KoSIT's verdict is read from its report (`rep:assessment` → `accept` or
`reject`); the exit code is only the fallback when no report was written.
Report messages of level `warning` arrive as `warnings`, errors as
`messages`, so a hint never reads as a rejection.

veraPDF: a PDF veraPDF cannot read fails the PDF/A check with veraPDF's own
reason. A run that stopped without a result (out of memory, an internal error)
judges nothing and is reported as an infrastructure error (`502`).

### Upload checks

Before any tool runs, the service reads the upload itself:

- An XML that declares a DOCTYPE — uploaded, sent alongside a PDF or attached
  to the PDF — fails the checks it would have gone through. E-invoice syntaxes
  (CII, UBL) use no DTD, and a DTD is the vehicle for entity expansion and
  external-entity attacks. KoSIT, Mustang and veraPDF refuse it on their own
  as well; the service does not hand such a document to them at all. The
  prolog is read up to the root element, so a DOCTYPE behind a long comment or
  in UTF-16 is found too. An XML whose prolog cannot be read (an unknown
  encoding, undecodable bytes) fails the same way: the check could not see
  what it declares.
- Every stream of a PDF is read, whatever it declares itself to be: raw and
  decoded with the filters a PDF reader applies (Flate with its predictors,
  ASCII hex, ASCII85, run length), with DOCTYPE and entity declarations
  looked for in UTF-8/16/32, UTF-7 and EBCDIC. A declaration in an attached
  file fails the Mustang check; one in any other stream (XMP metadata
  included) fails the Mustang and the PDF/A check. An encrypted PDF, a filter
  the scan cannot decode (LZW and others PDF/A does not permit), a stream that
  does not end within its bytes, or a PDF that unpacks beyond
  `BWP_VALIDATOR_PDF_SCAN_MAX_MB` (default 256) fails both checks as well.
- A `kind=pdf` upload without a `%PDF-` header fails the Mustang and PDF/A
  checks.

Both are verdicts about the document: the answer is HTTP 200 with failed
stages, so the plugin shows a failed check rather than an unreachable
validator. They are answered even while every validation slot is busy.

The XML attached to a PDF is unpacked for these checks and for
`embedded_xml_matches` only up to four times `BWP_VALIDATOR_MAX_UPLOAD_MB`; a
larger attachment is refused with `413`. The XMP metadata packet of the PDF is
never taken for the invoice.

## Production deployment with Caddy and Let’s Encrypt

The production Compose stack places the Flask validator and Caddy on an
private Docker bridge network. Only Caddy publishes host ports: TCP `80` for
the Let’s Encrypt HTTP-01 challenge and HTTPS redirects, TCP `443` for HTTPS,
and UDP `443` for HTTP/3. The validator only declares internal port `8080` with
`expose`; never publish or open that port on the host firewall.

### 1. Configure DNS and firewall

Before starting Caddy, create a DNS `A` record for the validator subdomain that
points to the server's public IPv4 address. If the server has working public
IPv6 connectivity, optionally create an `AAAA` record that points to its public
IPv6 address. Do not add an `AAAA` record unless the host is actually reachable
over IPv6, because Let’s Encrypt validation and client requests may use it.

Example:

```text
validator.example.de.  A     203.0.113.10
validator.example.de.  AAAA  2001:db8::10   # optional
```

Allow inbound TCP ports `80` and `443` in the host and provider firewalls.
Inbound UDP port `443` is optional and enables HTTP/3. Do **not** allow inbound
TCP port `8080`: it is private to Docker and bypassing Caddy would bypass HTTPS.

### 2. Create the production environment

In the folder that holds `compose.yaml`:

```bash
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
```

Set `BWP_VALIDATOR_DOMAIN` in `.env` to the DNS hostname and replace
the empty `BWP_VALIDATOR_TOKEN` value with the generated 64-character
hexadecimal secret. Generate a different secret for every customer
installation. Store the same value in the **Bearer token** field of the
Docker mode on the External validators card. It is an API secret, not a
WordPress nonce or a token supplied by Billworkplace. Do not commit `.env`,
publish the secret, or put it in the service URL. Compose refuses to start
when the secret is missing.

### 3. Start the stack

```bash
docker compose pull
docker compose up -d
```

The first command downloads the published images from their registries;
the second starts the stack. No local build is needed. The version selected
in `compose.yaml` must have been published for public pulls first. On first
run, `docker compose up -d` can also pull missing images automatically.

Caddy requests and renews a certificate automatically, explicitly using only
the Let’s Encrypt ACME issuer. Its `/data` and `/config` directories are backed
by persistent Docker volumes. The mounted `Caddyfile` deliberately does not
enable access logs, so Caddy does not record customer requests or invoice
bodies. The validator likewise does not log invoice contents. Uploaded XML/PDF
files live only in per-request temporary directories and are deleted before the
HTTP response is returned, including failed validations.

### 4. Verify HTTPS and the private validator port

After certificate issuance, check the public health endpoint. Without the
token it answers only `{"ok":true}`; the full status needs the token:

```bash
curl -fsS https://validator.example.de/health
curl -fsS -H "Authorization: Bearer $BWP_VALIDATOR_TOKEN" https://validator.example.de/health
```

Caddy forwards only `GET /health`, `POST /validate` and `POST /ocr`; every
other path answers `404` before it reaches the validator:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://validator.example.de/anything
# Expected: 404
```

From a machine outside the Docker host, verify that the internal validator port
is not reachable. A successful connection is a deployment error:

```bash
nc -vz -w 5 validator.example.de 8080
# Expected: connection refused or timeout
```

Also inspect Docker's published ports on the host. The output for `validator`
must not contain `8080`; only the Caddy bindings for `80` and `443` should be
published:

```bash
docker compose ps
docker port bwp-einvoice-validator
```

For local-only development without Caddy, `run-standalone.sh` can still bind
`127.0.0.1:8080`. Never use that helper to publish port `8080` on a production
server.

The service denies by default: every route except `/health` needs the token,
including `/ocr`, paths that do not exist and any route added later. `/health`
answers a caller without the token with `{"ok": true|false}` only; tool
versions, auth mode, limits and provenance go to the token holder. Without
`BWP_VALIDATOR_TOKEN` the image refuses every other route with
`503 auth_not_configured`, and `/health` answers `503 {"ok": false}`. Only
`BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=1` serves the routes and the full status
without a token (development mode), to server-side clients only: a request
carrying the `Origin` or `Sec-Fetch-*` headers a browser sends is treated as
unauthenticated, so a web page open on the same machine cannot use the
loopback port. The rule files are hashed for the token holder's `/health`
only. `run-standalone.sh` sets
that switch only when no token is given and the port is published on a
loopback address (`127.x.x.x`, `::1`); for any other binding without a token it
stops with an error. It hands the token to Docker through the environment, not
the command line, and starts the container with the same memory, process, CPU
and `/tmp` limits as the Compose file.

## Billworkplace verbinden

1. WordPress Admin öffnen.
2. **Einstellungen → E-Rechnung** aufrufen
   (`?page=bwp-settings&tab=einvoice`).
3. In der Karte **Externe Validatoren** **E-Rechnungs-Validierung aktivieren**
   einschalten und als **Validierungs-Modus** **Docker (Remote, eigene
   Infrastruktur)** wählen.
4. Unter **URL des Docker-Validators** die URL eintragen, zum Beispiel
   `https://validator.example.com`.
5. Für den Produktionsbetrieb denselben Bearer-Token wie
   `BWP_VALIDATOR_TOKEN` unter **Bearer-Token** hinterlegen.
6. **Standard-Profil** und **Timeout (s)** speichern, danach mit
   **Verbindung testen** prüfen.

Der Service hört intern ohne TLS auf Port `8080`. Für den produktiven Betrieb
steht davor Caddy als Reverse Proxy mit HTTPS.

## API

```text
GET /health
  -> 200 only when Java, both JARs, veraPDF and both KoSIT scenario files exist
     and the routes are usable (a token is set, or development mode is on)
  -> without a valid token: {"ok": true|false} and nothing else
  -> with the token (or in development mode) the full status:
  -> contract_version: response contract this container speaks
  -> auth: token | development | missing_token
  -> ocr_ready: tesseract and pdftoppm exist (not part of the 200/503 answer)

POST /validate
  Content-Type: multipart/form-data
  Authorization: Bearer <token>     # omitted only in development mode
  file=<binary>
  xml=<binary>                      # optional, only with kind=pdf
  kind=xml|pdf
  scenario=auto|xrechnung|en16931|zugferd|factur-x|peppol-bis
  deadline_seconds=<int>            # optional, shortens the job budget

POST /ocr
  Authorization: Bearer <token>     # omitted only in development mode
  file=<binary>                     # PDF, or a PNG, JPEG or TIFF image
  kind=pdf|image|auto
  lang=deu+eng
  deadline_seconds=<int>            # optional, shortens the OCR budget
```

Every multipart field is stored under a fixed path of its own; the client's
filename is used for logs only. Two uploads whose names are alike can
therefore never overwrite each other.

One request has one wall-clock budget (`BWP_VALIDATOR_JOB_BUDGET_SECONDS`, or
less when the client sends `deadline_seconds`). The tools run one after the
other; each gets what the ones before it left, capped by its own timeout. A
tool that would start with less than a second left is not started; its stage
reports `infrastructure_error: "timeout"` and the answer is a `504` with every
stage that did run. The service enforces this itself and does not rely on the
server's worker timeout.

A Mustang stage counts only when the report is complete and states a known
verdict (`<summary status="valid|invalid"/>`, also for its XML and PDF parts).
A cut, empty or unknown report is reported as `infrastructure_error:
"validator_process"`, never as `passed`; an invalid XML or PDF part fails the
stage. A rule set missing from the image is `infrastructure_error:
"missing_artifact"`, not a rejected invoice.

One request per document. A hybrid invoice is sent as `kind=pdf` with the
separately generated XML in the extra `xml` field: KoSIT judges that XML,
Mustang and veraPDF judge the PDF — so PDF/A, XMP and embedding findings are
part of the same answer. `kind=xml` covers XML-only documents, `kind=pdf`
without the extra field a PDF that carries no separate XML.

Successful validation execution returns the existing compatible JSON envelope:

```json
{
  "contract_version": 2,
  "stages": [
    {"id": "kosit_schematron", "status": "passed", "reason": "", "messages": [], "warnings": []},
    {"id": "mustang_zugferd", "status": "passed", "reason": "", "messages": [], "warnings": [],
     "pdf_status": "valid", "embedded_xml_matches": true}
  ],
  "validator_version": "kosit+mustang+verapdf"
}
```

### Response contract

`contract_version` names the payload shape, so the plugin can tell an old
container from a new one instead of guessing from missing fields:

| Version | Adds |
|---:|---|
| 1 (implicit, no field) | stages with `status`, `reason`, `messages`, `warnings` |
| 2 | `contract_version` itself, structured `findings` per stage, `pdf_status`, `embedded_xml_matches` and the original report as `report_xml_b64` on the Mustang stage |

Older containers keep working — the plugin parses their log lines through its
legacy path — but the validation rows then show raw lines instead of findings
per rule. Those containers cut every line at 300 characters, so rule texts are
lost and Mustang's ID list may end early; the Mustang row counts the errors
whose ID was cut off and recommends updating the container. The e-invoice
settings page says so after a connection test.

`embedded_xml_matches` is an advisory cross-check, present only when a PDF was
sent together with a separate XML: `true`/`false` say whether the XML attached
to the PDF carries the same content as the uploaded one (compared
whitespace-insensitively), `null` means the attachment could not be read and
nothing is claimed either way.

### Provenance

`/health` (for the token holder) and every `/validate` answer carry `provenance`: what produced the
verdicts. It is additive to contract 2 (older plugins ignore it).

| Field | Meaning |
|---|---|
| `source` | always `remote` |
| `manifest` | `complete`, `incomplete` (a field is unknown) or `missing` (no `manifest.json` in the image) |
| `tools` | `kosit`, `mustang`, `verapdf` versions from the image manifest; `""` when unknown — never guessed |
| `scenarios` | rule-set releases (`xrechnung`: release, version, sha256; `peppol_bis`: release) |
| `rules_sha256` | SHA-256 over every rule file under `scenarios/` (path and content), recomputed when a file changes |
| `image` | optional build identity (`IMAGE_REVISION` build argument) |
| `fingerprint` | SHA-256 over all of the above |

The image build writes `/opt/validator/manifest.json` from its pinned build
arguments. The plugin keys stored verdicts on the fingerprint: after an update
behind the same URL (new image, or rule files replaced in a mounted volume)
the earlier verdicts stay as historic records with their reports, but no
longer count as current for finalising. The audit log records the remote
versions from this block, not the versions of a local installation.

### Updating a running container

```bash
docker compose pull
docker compose up -d
curl -fsS -H "Authorization: Bearer $BWP_VALIDATOR_TOKEN" https://validator.example.de/health | jq .contract_version
```

`docker compose pull` fetches the current image from GHCR; `up -d` recreates
only what changed. The volumes holding Caddy's certificates survive, so no new
certificate is issued. Build locally instead of pulling with
`docker compose up -d --build`.

Operational failures use explicit HTTP errors: `413` for oversized uploads,
`503` when the configured concurrency limit is reached, `504` for validator
timeouts and `502` when an external validator cannot produce a usable report.
`/ocr` answers `503 ocr_unavailable` when its binaries are missing, `415
unsupported_image` or `413 image_too_large` for images it will not decode,
`422 ocr_failed` when a tool fails (the tool's output is logged, never
returned) and `507 storage_error` when an upload cannot be stored. Any other
fault is a JSON `500 internal_error` without detail.
An invalid invoice still returns its stage-level validation result rather than
being confused with an infrastructure outage. Every answer carries
`Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

## Resource settings

| Variable | Default | Purpose |
|---|---:|---|
| `JAVA_TOOL_OPTIONS` | `-Xms64m -Xmx1024m` | Upper heap bound inherited by Java processes. The service always appends `-XX:-UseBASE64Intrinsics` for the tools it starts (CVE-2026-114938). |
| `BWP_VALIDATOR_MAX_CONCURRENCY` | `1` | Maximum simultaneous `/validate` and `/ocr` requests together |
| `BWP_VALIDATOR_TIMEOUT_SECONDS` | `180` in Compose (`120` image default) | Cap for a single tool run |
| `BWP_VALIDATOR_JOB_BUDGET_SECONDS` | `280` | Wall-clock budget of one `/validate` request across all tools |
| `BWP_VALIDATOR_MAX_UPLOAD_MB` | `20` | Maximum multipart upload size |
| `BWP_VALIDATOR_PDF_SCAN_MAX_MB` | `256` | Bytes the DOCTYPE scan decodes from all streams of one PDF; a PDF beyond it fails the PDF checks |
| `BWP_VALIDATOR_MAX_REPORT_MB` | `32` | Report output a tool may write; a longer report counts as no report |
| `BWP_VALIDATOR_TOKEN` | required by Compose | Shared bearer token |
| `BWP_VALIDATOR_ALLOW_UNAUTHENTICATED` | `0` | `1` serves without a token (loopback development only) |
| `BWP_OCR_TIMEOUT_SECONDS` | `60` | Budget of one `/ocr` request: rendering and every page together |
| `BWP_OCR_MAX_PAGES` | `20` | Pages of a scanned PDF or TIFF the OCR endpoint reads |
| `BWP_OCR_RENDER_LONG_SIDE` | `3600` | Long side in pixels a PDF page is rendered to |
| `BWP_OCR_MAX_IMAGE_PIXELS` | `40000000` | Pixels an uploaded image page may have |

The Compose file and `run-standalone.sh` limit the container to 2 GB of
memory, 512 processes and 2 CPUs, run it with a read-only root filesystem,
mount `/tmp` as a 512 MB tmpfs and the home of the `validator` user
(UID/GID 10001) as a 64 MB tmpfs, drop all capabilities and forbid privilege
escalation. A tool runs in a process group
of its own and is killed with its children when its time is up; request
directories a killed worker left behind are removed at start-up and, at most
once a minute, by the next request.

The legacy per-tool timeout variables `BWP_VALIDATOR_KOSIT_TIMEOUT`,
`BWP_VALIDATOR_MUSTANG_TIMEOUT` and `BWP_VALIDATOR_VERAPDF_TIMEOUT` remain
supported as overrides.

## Build the validator locally

Alternatively, a recipient can build the image on their own infrastructure
from a copy of this service directory. The build downloads the base image,
tools and dependencies directly from the upstream locations in `Dockerfile`.
The recipient needs Docker, internet access and this source directory.

From the service directory:

```bash
docker build --platform linux/amd64 -t bwp-validator:local .
```

For the production stack, first configure `.env`, DNS and the firewall as
described above. Save the following as `compose.local.yaml` in the same folder:

```yaml
services:
  validator:
    image: bwp-validator:local
    pull_policy: never
```

Then start the stack using the locally built validator image:

```bash
docker compose -f compose.yaml -f compose.local.yaml up -d
```

Caddy is still downloaded from its upstream registry. Running `compose.yaml`
without this override uses the published Billworkplace validator image.
For updates, rebuild locally before running the same Compose command again.

The shipped `compose.build.yaml` combines the local image and build context.
The short instructions use it directly:

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

## Licences and source-code access

The service code is under GPL-3.0-or-later, see [LICENSE](LICENSE). The
included third-party tools and their licences are listed in [NOTICE](NOTICE);
the licence texts and original notices are in [licenses/](licenses/README.md).
[SOURCES.md](SOURCES.md) names where the source code of every component of
an image is available. The Docker build copies all of them into
`/opt/validator/` of the image.

The validation tools are independent projects. This project is not affiliated
with, endorsed or certified by KoSIT, Mustangproject or the veraPDF
consortium. Please report problems with this container to this project first.

## Image tags

Every release of the image publishes three tags of
`ghcr.io/billworkplace/validator`. The image is built in the public
repository https://github.com/billworkplace/validator from a version tag:

| Tag | Meaning |
|---|---|
| `<version>` from the `VERSION` file (e.g. `2026.11.1`) | Release of the service; never overwritten: the build stops when the version is published already, so a change to the image raises the version. |
| `sha-<commit>` (first 12 characters) | The exact build of a commit. |
| `latest` | The newest build; convenient, not reproducible. |

`compose.yaml` runs the version tag of the checkout. Set
`BWP_VALIDATOR_IMAGE_TAG` in `.env` to run another published tag (for example
a `sha-<commit>` tag); a version raised in the checkout exists only after
its release is built.

## Technical note: pinned inputs

| Component | Pin | Source | Integrity check |
|---|---|---|---|
| Eclipse Temurin JRE | `17.0.19_10-jre-jammy` | Docker Hub official image | image index digest `sha256:1e38389ecd9e5c444e40d4385be4a4a5f56a836a38a6e41c099810c32ec1c595` |
| KoSIT validationtool | `1.6.3` | `itplr-kosit/validator` GitHub release | SHA-256 `799e64befca97d4080e03608c80b85dd5a5ecc5f4ae4f35d1116ec2855b9a7c9` |
| XRechnung config | `3.0.2`, release `2026-08-31` (CEN Schematron 1.3.16) | `itplr-kosit/validator-configuration-xrechnung` GitHub release | SHA-256 `2530cd107c414511c5d0462ec10f886910395abfca820db82e83d70bf01221a8` |
| Peppol BIS config | commit `cc3186a972e74dd5266f1dc3258be7f7aeb17328`, tree `d7fd5ccf0753f019db00245ec14572f733733bf0` | official `itplr-kosit/validator-configuration-bis` mirror | fetched with git (object hashes checked, `transfer.fsckObjects`); the build stops unless commit and tree match the pins |
| Mustang CLI | `2.26.0` (ZUGFeRD 2.5.2 / Factur-X 1.09.2 rules) | Maven Central `org.mustangproject:Mustang-CLI` | SHA-256 `42d7868cb68264874a7b8cab4c3587b03b23ccc7cd72373da917f66758bb9736` plus CLI smoke test |
| veraPDF Greenfield | `1.30.2` | `software.verapdf.org/rel/1.30` | official GPG signature, fingerprint `13DD 102B 4DD6 9354 D12D E5A8 3184 8632 78B1 7FE7` |
| Caddy | `2.10.2-alpine` | Docker Hub official image | image index digest `sha256:4c6e91c6ed0e2fa03efd5b44747b625fec79bc9cd06ac5235a779726618e530d` |
| gunicorn | `23.0.0` | PyPI (`requirements.txt`) | hash pin; 23.0.0 fixes the request smuggling issue CVE-2024-6827 of 22.0.0 |
| Flask, Werkzeug, lxml and their dependencies | see `requirements.txt` | PyPI | every package, including the indirect ones, pinned by version and hash; installed with `--require-hashes --only-binary=:all:` |

The Docker build deliberately fails unless the two JARs, both KoSIT scenario
files and the veraPDF binary exist. veraPDF installs its launcher at
`verapdf-installed/verapdf`; the image adds the stable service wrapper
`verapdf-installed/bin/verapdf` expected by `app.py`. The build also executes
these smoke tests:

```bash
java -jar /opt/validator/validationtool.jar --help >/dev/null
java -jar /opt/validator/mustang-cli.jar --help >/dev/null
/opt/validator/verapdf-installed/bin/verapdf --version
```

### Known limitations

- Building requires outbound HTTPS access to Docker Hub, GitHub, Maven Central,
  `software.verapdf.org` and `keyserver.ubuntu.com`.
- The base images are pinned by the digest of their multi-arch index; update
  tag and digest together. For an air-gapped setup, mirror the inputs
  internally and pin the mirrored OCI manifests by digest.
- The container is an additional deep-validation service, not a replacement for
  Billworkplace's local validation pipeline.

## Security checklist

- Replace the `.env.example` domain and token placeholders before deployment;
  keep `.env` readable by its owner only (`chmod 600 .env`).
- Keep the required `BWP_VALIDATOR_TOKEN` secret and terminate TLS at Caddy.
  Everything but the bare readiness of `/health` needs the token.
- Do not expose the validator port (`8080`) publicly. In `compose.yaml` the
  validator sits on an internal network without outbound access; only Caddy
  reaches the internet and is published.
- Caddy forwards only the routes the plugins use (`GET /health`,
  `POST /validate`, `POST /ocr`). A route the service gains later must be
  added to both `Caddyfile` and the inline config in `compose.yaml`.
- The validator runs with a read-only root filesystem; only `/tmp` and its
  user's home are writable, both in memory.
- Both containers drop all Linux capabilities (Caddy keeps
  `NET_BIND_SERVICE`), run with `no-new-privileges` and rotate their logs
  (3 × 10 MB).
- Do not enable request access logs or invoice-body logging. The service logs
  at `INFO` (`BWP_VALIDATOR_LOG_LEVEL`); `DEBUG` adds tool output, which can
  quote invoice content, and is meant for troubleshooting only. Uploads are
  logged by extension and size, never by filename.
- Keep the default low concurrency on a 4 GB server unless load tests justify a
  change.
