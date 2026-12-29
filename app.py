"""Billworkplace PRO self-hosted e-invoice validator HTTP wrapper.

The container combines KoSIT scenarios, Mustang CLI and veraPDF. Uploaded
customer documents only live in a per-request temporary directory and are
removed before the response is returned.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request
from lxml import etree
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.utils import secure_filename

ROOT = Path("/opt/validator")
KOSIT_JAR = ROOT / "validationtool.jar"
MUSTANG_JAR = ROOT / "mustang-cli.jar"
SCENARIOS_XR = ROOT / "scenarios/xrechnung/scenarios.xml"
SCENARIOS_PEPPOL = ROOT / "scenarios/peppol-bis/scenarios.xml"
VERAPDF_BIN = ROOT / "verapdf-installed/bin/verapdf"
# Written by the image build: the tool versions and rule-set releases it pinned.
MANIFEST = ROOT / "manifest.json"
TEMP_ROOT = Path(os.environ.get("BWP_VALIDATOR_TEMP_DIR", "/tmp/bwp-validator"))


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


# A token of blanks is no token.
TOKEN = os.environ.get("BWP_VALIDATOR_TOKEN", "").strip()
# Serving /validate and /ocr without a token is the local development setup
# only: the standalone launcher sets this for a port published on loopback.
# An image started without a token and without this switch refuses both
# routes instead of answering anyone who can reach it.
ALLOW_UNAUTHENTICATED = _flag("BWP_VALIDATOR_ALLOW_UNAUTHENTICATED")

# Response contract between this container and the plugin. Bumped whenever the
# payload gains something the plugin needs: 2 added structured `findings` per
# stage, `embedded_xml_matches`, and this field itself. The plugin compares it
# with the version it expects and points the operator at a container update;
# older containers keep working through the legacy parsing path.
CONTRACT_VERSION = 2


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be greater than zero")
    return value


PROCESS_TIMEOUT = _positive_int("BWP_VALIDATOR_TIMEOUT_SECONDS", 120)
KOSIT_TIMEOUT = _positive_int("BWP_VALIDATOR_KOSIT_TIMEOUT", PROCESS_TIMEOUT)
MUSTANG_TIMEOUT = _positive_int("BWP_VALIDATOR_MUSTANG_TIMEOUT", PROCESS_TIMEOUT)
VERAPDF_TIMEOUT = _positive_int("BWP_VALIDATOR_VERAPDF_TIMEOUT", PROCESS_TIMEOUT)
# Wall-clock budget of one /validate request across all of its tools. The
# per-tool timeouts above only cap a single tool; a client may ask for less
# (`deadline_seconds`, its own HTTP timeout minus a margin). Every tool gets
# what is left, and a tool without time left is reported as timed out
# instead of being started. The service enforces this itself: a server
# worker timeout does not stop a request thread.
JOB_BUDGET = _positive_int("BWP_VALIDATOR_JOB_BUDGET_SECONDS", 280)
MAX_CONCURRENCY = _positive_int("BWP_VALIDATOR_MAX_CONCURRENCY", 1)
MAX_UPLOAD_MB = _positive_int("BWP_VALIDATOR_MAX_UPLOAD_MB", 20)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
# Output a tool may write to stdout (the Mustang and veraPDF reports) and to
# stderr. Beyond that, output is read and dropped instead of held in memory;
# a cut report is never taken for a complete one.
MAX_REPORT_BYTES = _positive_int("BWP_VALIDATOR_MAX_REPORT_MB", 32) * 1024 * 1024
STDERR_MAX_BYTES = 64 * 1024
# A tool is not started with less time than this left in the budget.
MIN_TOOL_SECONDS = 1.0

# Namespace of the KoSIT validation report (VARL) since validator 1.x.
KOSIT_NS = {"rep": "http://www.xoev.de/de/validator/varl/1"}
SVRL_NS = {"svrl": "http://purl.oclc.org/dsdl/svrl"}
# One pool for /validate and /ocr: both start Java or tesseract processes, so
# MAX_CONCURRENCY bounds their combined load, not each route on its own.
WORK_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENCY)
# Budget of one /ocr request: rendering and every page together.
OCR_TIMEOUT = _positive_int("BWP_OCR_TIMEOUT_SECONDS", 60)
# Pages of a PDF the OCR endpoint renders at most; every page is an image of
# several megabytes and a tesseract run of its own.
OCR_MAX_PAGES = _positive_int("BWP_OCR_MAX_PAGES", 20)
# Long side in pixels a PDF page is rendered to for OCR (about 300 dpi for
# A4), whatever page size the PDF declares.
OCR_RENDER_LONG_SIDE = _positive_int("BWP_OCR_RENDER_LONG_SIDE", 3600)
# Pixels an uploaded image page may have; tesseract decodes the whole image
# into memory before reading it.
OCR_MAX_IMAGE_PIXELS = _positive_int("BWP_OCR_MAX_IMAGE_PIXELS", 40_000_000)
# Recognised text a single page may return.
OCR_MAX_TEXT_BYTES = 2 * 1024 * 1024
# Bytes of an XML upload read before its root element to find a DOCTYPE.
PROLOG_SCAN_BYTES = 65536
# The XML attached to a hybrid PDF is unpacked up to this size, the size an
# XML upload may have itself; a deflated stream of a few kilobytes could
# otherwise expand into gigabytes. The limit holds for all streams of one PDF
# together, so many cut-off streams cannot multiply the work.
EMBEDDED_XML_MAX_BYTES = MAX_UPLOAD_BYTES
# XML-like streams of one PDF that are looked into at most. A hybrid invoice
# carries one attachment; a PDF with hundreds is no reason to inflate them all.
EMBEDDED_XML_MAX_CANDIDATES = 16
# Bytes the DOCTYPE scan of a PDF decodes from all its streams together. A
# generated invoice stays far below it; a PDF that unpacks beyond it cannot be
# checked completely and is refused instead of reaching the tools unchecked.
PDF_SCAN_MAX_BYTES = _positive_int("BWP_VALIDATOR_PDF_SCAN_MAX_MB", 256) * 1024 * 1024
# Request directories older than this were left by a worker that was killed
# mid-request; no live request runs longer than its budget.
STALE_TEMP_SECONDS = max(JOB_BUDGET, OCR_TIMEOUT) + 300
STALE_TEMP_PREFIXES = ("request-", "ocr-", "kosit-")
TEMP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

# Monotonic clock of every budget; a seam for tests.
_now = time.monotonic

# ── Logging ────────────────────────────────────────────────────────────
# INFO → stdout  (captured by `docker logs` or journald)
# WARNING/ERROR → stderr  (clearly visible in container error streams)
_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setLevel(logging.DEBUG)
_stdout_handler.addFilter(lambda r: r.levelno < logging.WARNING)
_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setLevel(logging.WARNING)
_fmt = logging.Formatter("%(asctime)s %(levelname)-8s [bwp-validator] %(message)s")
_stdout_handler.setFormatter(_fmt)
_stderr_handler.setFormatter(_fmt)
logger = logging.getLogger("bwp-validator")
# DEBUG adds tool output, which can quote invoice content; it is for
# troubleshooting only.
logger.setLevel(os.environ.get("BWP_VALIDATOR_LOG_LEVEL", "INFO").strip().upper() or "INFO")
if not logger.handlers:
    logger.addHandler(_stdout_handler)
    logger.addHandler(_stderr_handler)
logger.propagate = False

# No static file route: the service answers its API and nothing else.
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

if not TOKEN and ALLOW_UNAUTHENTICATED:
    logger.warning(
        "Development mode: every route answers without a token. Publish "
        "this port on loopback only; set BWP_VALIDATOR_TOKEN for any other use."
    )
elif not TOKEN:
    logger.error(
        "BWP_VALIDATOR_TOKEN is not set — every route except the readiness of "
        "/health refuses every request. Set a token, or "
        "BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=1 for a loopback-only development "
        "container."
    )


# ── Helpers ────────────────────────────────────────────────────────────


def _auth_mode() -> str:
    """token, development (explicitly open) or missing_token."""
    if TOKEN:
        return "token"
    return "development" if ALLOW_UNAUTHENTICATED else "missing_token"


def _from_browser(req) -> bool:
    """True for a request a browser sends on behalf of a web page.

    Browsers name the page in `Origin` (on every POST, also with mode
    no-cors and after DNS rebinding) and add the Fetch Metadata headers; the
    plugin's server-side HTTP client sends neither.
    """
    return any(name in req.headers for name in ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode"))


def _auth_ok(req) -> bool:
    if not TOKEN:
        # Development mode answers without a token on loopback only. A page
        # open in a browser on the same machine reaches loopback too, so a
        # request a browser sends is not served.
        return ALLOW_UNAUTHENTICATED and not _from_browser(req)
    header = req.headers.get("Authorization", "")
    # Compared as bytes: compare_digest() raises for non-ASCII str input,
    # which a client could otherwise use to provoke a 500.
    return hmac.compare_digest(header.encode("utf-8", "surrogateescape"), f"Bearer {TOKEN}".encode("utf-8"))


def _auth_refusal(route: str):  # noqa: ANN202 - Flask response tuple or None
    """The answer for a request that may not use a protected route, or None."""
    if _auth_ok(request):
        return None
    if _auth_mode() == "missing_token":
        logger.warning("%s: refused, no token is configured", route)
        return jsonify({"error": "auth_not_configured", "message": "the validator has no access token configured"}), 503
    logger.warning("%s: unauthorized request from %s", route, request.remote_addr)
    return jsonify({"error": "unauthorized"}), 401


# ── Budgets and tool runs ──────────────────────────────────────────────


class Budget:
    """Wall-clock budget shared by the tool runs of one request."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.deadline = _now() + seconds

    def remaining(self) -> float:
        return self.deadline - _now()

    def tool_timeout(self, configured: float) -> float | None:
        """Timeout for the next tool, None when too little time is left to start it."""
        left = self.remaining()
        if left < MIN_TOOL_SECONDS:
            return None
        return min(float(configured), left)


def _request_budget(raw: str | None, cap: int) -> Budget:
    """The service budget, shortened to a positive deadline the client sent."""
    seconds = cap
    try:
        requested = int((raw or "").strip())
    except ValueError:
        requested = 0
    if requested > 0:
        seconds = min(cap, requested)
    return Budget(seconds)


class BudgetExhausted(Exception):
    """No time is left in the request budget to start the next tool."""


class ToolRun:
    """Exit code and bounded output of one tool run."""

    __slots__ = ("returncode", "stdout", "stderr", "stdout_truncated")

    def __init__(self, returncode: int, stdout: bytes, stderr: bytes, stdout_truncated: bool = False) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.stdout_truncated = stdout_truncated


class _Capture:
    """Reads a pipe to its end and keeps at most `limit` bytes of it."""

    def __init__(self, stream: Any, limit: int) -> None:
        self._chunks: list[bytes] = []
        self._size = 0
        self.truncated = False
        self._thread = threading.Thread(target=self._read, args=(stream, limit), daemon=True)
        self._thread.start()

    def _read(self, stream: Any, limit: int) -> None:
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                room = limit - self._size
                if room > 0:
                    kept = chunk[:room]
                    self._chunks.append(kept)
                    self._size += len(kept)
                if len(chunk) > max(room, 0):
                    self.truncated = True
        except (OSError, ValueError):
            pass
        finally:
            stream.close()

    def join(self, timeout: float | None = None) -> bool:
        """True once the pipe is read to its end."""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def data(self) -> bytes:
        return b"".join(self._chunks)


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


# HotSpot's AVX-512 Base64 decoder wrote past its output buffer on some
# x86-64 CPUs (CVE-2026-114938, OpenJDK 17.0.6 and later). The pinned base
# image carries the fix (17.0.21.1); the intrinsic stays off as a second line
# of defence for images built on an older base. Every JVM a tool starts runs
# without it, whatever JAVA_TOOL_OPTIONS the deployment sets; the flag exists
# on every architecture.
JVM_REQUIRED_OPTION = "-XX:-UseBASE64Intrinsics"


def _tool_env() -> dict[str, str]:
    """Environment of a tool process: the service's own, with the required JVM option last."""
    env = dict(os.environ)
    options = [option for option in env.get("JAVA_TOOL_OPTIONS", "").split() if "UseBASE64Intrinsics" not in option]
    env["JAVA_TOOL_OPTIONS"] = " ".join(options + [JVM_REQUIRED_OPTION])
    return env


def _run_tool(cmd: list[str], timeout: float, stdout_limit: int = MAX_REPORT_BYTES) -> ToolRun:
    """Run a tool with a hard timeout and bounded captured output.

    The tool runs in a process group of its own; on timeout the whole group is
    killed, so a JVM or a shell wrapper leaves no process behind. Output
    beyond the limits is read and dropped; `stdout_truncated` tells a cut
    report from a complete one.

    Raises subprocess.TimeoutExpired once the tool is killed, and OSError
    when it cannot be started.
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=_tool_env(),
    )
    stdout = _Capture(proc.stdout, stdout_limit)
    stderr = _Capture(proc.stderr, STDERR_MAX_BYTES)
    try:
        proc.wait(timeout=max(timeout, 0.001))
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.wait()
        stdout.join()
        stderr.join()
        raise
    # A process the tool started may still hold the pipes open; it is still in
    # the tool's group, so the group can be ended without touching others.
    if not (stdout.join(5) and stderr.join(5)):
        _kill_group(proc)
        stdout.join()
        stderr.join()
    return ToolRun(proc.returncode, stdout.data(), stderr.data(), stdout.truncated)


def _sweep_stale_temp() -> int:
    """Remove request directories a killed worker left behind; returns how many.

    A worker that is killed mid-request never reaches its cleanup, and its
    directory holds customer documents. Only the service's own prefixes are
    touched.
    """
    removed = 0
    limit = time.time() - STALE_TEMP_SECONDS
    try:
        entries = list(TEMP_ROOT.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(STALE_TEMP_PREFIXES):
            continue
        try:
            if entry.lstat().st_mtime >= limit:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    if removed:
        logger.warning("removed %d stale request directories", removed)
    return removed


_last_sweep = 0.0
_sweep_lock = threading.Lock()


def _sweep_stale_temp_now_and_then() -> None:
    """Sweep at most once a minute, from the request that comes along."""
    global _last_sweep
    with _sweep_lock:
        if _now() - _last_sweep < 60:
            return
        _last_sweep = _now()
    _sweep_stale_temp()


_sweep_stale_temp()


# ── Upload checks ──────────────────────────────────────────────────────


DOCTYPE_REFUSED = (
    "The XML declares a DOCTYPE, or its prolog cannot be read. E-invoice "
    "syntaxes (CII, UBL) use no DTD, so the document was not processed."
)
NOT_A_PDF = "The upload is not a PDF (no %PDF- header), so the PDF checks cannot pass."
PDF_DOCTYPE_REFUSED = (
    "A stream of the PDF declares a DOCTYPE or an entity. E-invoice syntaxes and "
    "XMP metadata use no DTD, so the document was not processed."
)
PDF_UNCHECKABLE_REFUSED = (
    "The PDF is encrypted, uses a stream filter the service cannot read, or "
    "unpacks beyond the scan limit, so it could not be checked for a DOCTYPE "
    "and was not processed. PDF/A permits neither encryption nor LZW streams."
)


def _declares_doctype(source: Path | bytes) -> bool:
    """True when the XML carries a DOCTYPE, or cannot be read up to its root.

    No e-invoice syntax uses a DTD. A DOCTYPE is the vehicle for entity
    expansion and external entity attacks; this service does not hand such a
    document to KoSIT, Mustang or veraPDF.

    The prolog is read with lxml up to the root element, so a DOCTYPE behind a
    long comment or in UTF-16 is found as well. Entities are neither resolved
    nor loaded on the way. A prolog lxml cannot read (an encoding it does not
    know, bytes it cannot decode) is not shown to the tools either: their
    parsers might read it, and this check could not see what it declares.
    """
    try:
        if isinstance(source, Path):
            with source.open("rb") as handle:
                head = handle.read(PROLOG_SCAN_BYTES)
        else:
            head = source[:PROLOG_SCAN_BYTES]
    except OSError:
        return True
    if _has_dtd_marker(head):
        return True
    if not head.strip() and len(head) < PROLOG_SCAN_BYTES:
        # An empty document declares nothing; the tools report it.
        return False
    try:
        with source.open("rb") if isinstance(source, Path) else io.BytesIO(source) as stream:
            for _, element in etree.iterparse(stream, events=("start",), resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False):
                docinfo = element.getroottree().docinfo
                return bool(docinfo.doctype) or docinfo.internalDTD is not None
    except Exception:  # noqa: BLE001 - any failure to read the prolog refuses the document
        return True
    # No root element at all: nothing a tool could validate either.
    return True


# DOCTYPE and entity declarations as they appear in the bytes of a document:
# matched after removing NUL bytes, so UTF-16 and UTF-32 in either byte order
# are found as well, and in the UTF-7 forms of "<" and "<!".
_DTD_MARKERS = (b"<!doctype", b"<!entity", b"+adw-!doctype", b"+adw-!entity", b"+adwaiq-doctype", b"+adwaiq-entity")
# The same declarations in the EBCDIC code pages Java's XML parsers read
# (cp1047 and cp1140 write "<!" like cp037).
_DTD_MARKERS_EBCDIC = tuple(
    marker.encode(codec) for codec in ("cp037", "cp273", "cp500") for marker in ("<!DOCTYPE", "<!ENTITY")
)
# Bytes kept from the end of one chunk for the next, so a marker spanning the
# border is found: the longest marker in UTF-32 is well below this.
_DTD_MARKER_OVERLAP = 64


def _has_dtd_marker(data: bytes) -> bool:
    """True when the bytes contain a DOCTYPE or entity declaration in any encoding the scan knows."""
    if any(marker in data for marker in _DTD_MARKERS_EBCDIC):
        return True
    folded = data.replace(b"\x00", b"").lower()
    return any(marker in folded for marker in _DTD_MARKERS)


def _looks_like_pdf(file_path: Path) -> bool:
    """A PDF starts with %PDF- within its first kilobyte (ISO 32000)."""
    try:
        with file_path.open("rb") as handle:
            return b"%PDF-" in handle.read(1024)
    except OSError:
        return False


def _secure_parser(**options: Any) -> Any:
    """lxml parser that never resolves entities, loads a DTD or touches the network."""
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, **options)


def _looks_like_peppol(file_path: Path) -> bool:
    """Detect Peppol BIS Billing identifiers without retaining upload data."""
    try:
        with file_path.open("rb") as handle:
            for _, element in etree.iterparse(handle, events=("end",), recover=False, resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False):
                local_name = etree.QName(element).localname
                if local_name in {"CustomizationID", "ProfileID"}:
                    value = (element.text or "").lower()
                    if "peppol" in value or "billing:3" in value:
                        return True
                # Drop what was read, siblings included, so the tree does not
                # grow with the document.
                element.clear()
                while element.getprevious() is not None:
                    del element.getparent()[0]
    except (OSError, etree.XMLSyntaxError, ValueError):
        return False
    return False


# ── Profile contract ───────────────────────────────────────────────────
# Mirrors the PHP BwpEinvoiceProfileMatrix. Both sides are tested against
# tests/fixtures/profile-contract.json so Docker and local runs agree.

XRECHNUNG_3_IDS = {
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0#conformant#urn:xeinkauf.de:kosit:extension:xrechnung_3.0",
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0#compliant#urn:xeinkauf.de:kosit:xrechnung:cvd_0.9",
}
EN16931_ID = "urn:cen.eu:en16931:2017"


def _specification_id(file_path: Path) -> str:
    """Read BT-24 (CII GuidelineSpecifiedDocumentContextParameter/ID or UBL CustomizationID)."""
    in_guideline = False
    try:
        with file_path.open("rb") as handle:
            for event, element in etree.iterparse(handle, events=("start", "end"), recover=False, resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False):
                local_name = etree.QName(element).localname
                if local_name == "GuidelineSpecifiedDocumentContextParameter":
                    in_guideline = event == "start"
                    continue
                if event == "start":
                    # BT-24 sits in the document header; stop before the body.
                    if local_name in {"SupplyChainTradeTransaction", "InvoiceLine", "CreditNoteLine"}:
                        break
                    continue
                if (in_guideline and local_name == "ID") or local_name == "CustomizationID":
                    return (element.text or "").strip()
    except (OSError, etree.XMLSyntaxError, ValueError):
        return ""
    return ""


def _profile_family(specification_id: str) -> str:
    value = specification_id.strip().lower()
    if not value:
        return "unknown"
    if "xrechnung" in value:
        return "xrechnung"
    if "peppol.eu" in value or "poacc:billing:3" in value:
        return "peppol_bis"
    if value.endswith(":extended"):
        return "extended"
    if value.endswith(":basicwl"):
        return "basic_wl"
    if value.endswith(":basic"):
        return "basic"
    if value.endswith(":minimum"):
        return "minimum"
    if value == EN16931_ID:
        return "en16931"
    return "unknown"


def _kosit_scenario_for(specification_id: str) -> str:
    """KoSIT rule set matching BT-24: xrechnung, en16931, peppol-bis, auto, or '' (none exists)."""
    value = specification_id.strip()
    if not value:
        return "auto"
    if value in XRECHNUNG_3_IDS:
        return "xrechnung"
    if value == EN16931_ID:
        return "en16931"
    if _profile_family(value) == "peppol_bis":
        return "peppol-bis"
    return ""


def _auto_is_peppol(file_path: Path) -> bool:
    """Whether an "auto" request belongs to the Peppol rules.

    BT-24 decides first: an XRechnung or EN 16931 profile keeps the XRechnung
    rules although the business process (ProfileID) is the usual Peppol one.
    Only without a known BT-24 the Peppol identifiers anywhere in the header
    decide.
    """
    family = _profile_family(_specification_id(file_path))
    if family == "peppol_bis":
        return True
    if family != "unknown":
        return False
    return _looks_like_peppol(file_path)


def _scenario_path(scenario: str, file_path: Path) -> Path | None:
    """Locate the immutable KoSIT configuration for the requested profile."""
    if scenario in {"peppol", "peppol-bis", "peppol-bis-billing-3"}:
        return SCENARIOS_PEPPOL if SCENARIOS_PEPPOL.is_file() else None
    if scenario == "auto" and SCENARIOS_PEPPOL.is_file() and _auto_is_peppol(file_path):
        return SCENARIOS_PEPPOL
    if scenario in {"auto", "xrechnung", "en16931", "zugferd", "factur-x"}:
        return SCENARIOS_XR if SCENARIOS_XR.is_file() else None
    return None


# ── Mustang report ─────────────────────────────────────────────────────

_LOCATION_STEP = re.compile(r"/(?:(?:\*|[A-Za-z][\w.-]*):)?([A-Za-z][\w.-]*)((?:\[[^\]]*\])*)")
# Mustang 2.27 names some elements as Q{namespace}name instead of prefix:name.
_LOCATION_NAMESPACE = re.compile(r"/Q\{[^}]*\}")
_AREA_BY_ELEMENT = {
    "SellerTradeParty": "seller",
    "SellerTaxRepresentativeTradeParty": "seller",
    "AccountingSupplierParty": "seller",
    "BuyerTradeParty": "buyer",
    "AccountingCustomerParty": "buyer",
    "ApplicableHeaderTradeDelivery": "delivery",
    "Delivery": "delivery",
    "ApplicableHeaderTradeSettlement": "settlement",
    "PaymentMeans": "settlement",
    "TaxTotal": "settlement",
    "LegalMonetaryTotal": "settlement",
}
_LINE_ELEMENTS = {"IncludedSupplyChainTradeLineItem", "InvoiceLine", "CreditNoteLine"}


def _location_area(location: str) -> tuple[str, int]:
    """Summarise an XPath location as a document area (seller, buyer, line …) and line number."""
    area = "document"
    for name, predicates in _LOCATION_STEP.findall(_LOCATION_NAMESPACE.sub("/", location or "")):
        if name in _LINE_ELEMENTS:
            numbers = re.findall(r"\[(\d+)\]", predicates)
            return "line", int(numbers[-1]) if numbers else 0
        if name in _AREA_BY_ELEMENT and area == "document":
            area = _AREA_BY_ELEMENT[name]
    return area, 0


def _mustang_finding(node: Any, section: str) -> dict[str, Any]:
    raw = " ".join("".join(node.itertext()).split())
    # "[ID rule] from /file)" at the end; since 2.27 "([ID rule] from /file)".
    source_match = re.search(r"\(?\bfrom\s+(/\S+?)\)?\s*$", raw)
    source = source_match.group(1) if source_match else ""
    if source_match:
        raw = raw[: source_match.start()].rstrip()
    id_match = re.search(r"\[ID\s+([^\]]+)\]", raw)
    message_id = id_match.group(1).strip() if id_match else ""
    text = re.sub(r"\(?\[ID\s+[^\]]+\]", "", raw).strip()
    rule_match = re.match(r"^\[([A-Za-z][A-Za-z0-9-]*)\]\s*-?\s*", text)
    rule_id = rule_match.group(1) if rule_match else message_id
    if rule_match:
        text = text[rule_match.end():]
    location = node.get("location") or ""
    area, line = _location_area(location)
    try:
        type_code = int(node.get("type") or 0)
    except ValueError:
        type_code = 0
    return {
        "severity": etree.QName(node).localname,
        "type": type_code,
        "rule_id": rule_id,
        "message_id": message_id or rule_id,
        "text": text.strip(),
        "location": location,
        "area": area,
        "line": line,
        "source": source,
        "section": section,
    }


_PDFA_PROFILE = re.compile(r"PDF/A-(\w+)")
_PDFA_RESULT = re.compile(r"ValidationResult \[flavour=(\w+),.*isCompliant=false\]", re.S)
_PDFA_ASSERTION = re.compile(
    r"TestAssertion \[ruleId=RuleId \[specification=([^,\]]+), clause=([\w.]+), testNumber=(\d+)\], "
    r"status=failed, message=(.*?), location=Location \["
)


def _pdfa_findings(container: Any) -> list[dict[str, Any]]:
    """Findings from the veraPDF result in the <pdf> part.

    One error per failed rule, with the number of places it failed at. Since
    2.27 Mustang includes veraPDF's own XML report; earlier versions write the
    result as text and list a limited number of assertions.
    """
    reports = list(container.iter("validationReport"))
    if not reports:
        return _pdfa_text_findings("".join(container.itertext()))
    findings = []
    for report in reports:
        if (report.get("isCompliant") or "").strip().lower() != "false":
            continue
        flavour = _PDFA_PROFILE.search(report.get("profileName") or "")
        rules: dict[str, dict[str, Any]] = {}
        for node in report.iter("rule"):
            if node.get("status") != "failed":
                continue
            failed = node.get("failedChecks") or ""
            rules[f"{node.get('clause') or ''}-{node.get('testNumber') or ''}"] = {
                "specification": (node.get("specification") or "").strip(),
                "message": " ".join((node.findtext("description") or "").split()),
                "count": int(failed) if failed.isdecimal() else 1,
            }
        findings.extend(_pdfa_rule_findings(flavour.group(1).upper() if flavour else "", rules))
    return findings


def _pdfa_text_findings(text: str) -> list[dict[str, Any]]:
    result = _PDFA_RESULT.search(text)
    if result is None:
        return []
    flavour = result.group(1).upper()
    rules: dict[str, dict[str, Any]] = {}
    for specification, clause, test, message in _PDFA_ASSERTION.findall(text):
        rule = f"{clause}-{test}"
        if rule not in rules:
            rules[rule] = {"specification": specification.strip(), "message": " ".join(message.split()), "count": 0}
        rules[rule]["count"] += 1
    return _pdfa_rule_findings(flavour, rules)


def _pdfa_rule_findings(flavour: str, rules: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    label = f"PDF/A-{flavour}" if flavour else "PDF/A"
    findings = []
    for rule, data in rules.items():
        count = f" ({data['count']} occurrences)" if data["count"] > 1 else ""
        findings.append({
            "severity": "error",
            "type": 0,
            "rule_id": rule,
            "message_id": rule,
            "text": f"{label}: {data['message']}{count}",
            "location": "",
            "area": "document",
            "line": 0,
            "source": data["specification"],
            "section": "pdf",
        })
    return findings


def _mustang_report_payload(stdout: bytes) -> bytes:
    """Cut the <validation> report out of Mustang stdout; b"" when there is none."""
    start = stdout.find(b"<validation")
    if start < 0:
        return b""
    end = stdout.rfind(b"</validation>")
    return stdout[start : end + len(b"</validation>")] if end > start else stdout[start:]


# The verdicts a Mustang <summary status="…"/> states.
MUSTANG_VERDICTS = {"valid", "invalid"}


def _parse_mustang_report(stdout: bytes) -> dict[str, Any] | None:
    """Parse the XML report Mustang writes to stdout.

    None unless the report is complete and states its verdict: a cut or
    malformed report, another root element, or a missing or unknown summary
    status says nothing about the document, so the stage reports an
    unavailable check instead of a pass. The XML and PDF parts may carry a
    summary of their own; when they do, it must be a known verdict as well.
    """
    payload = _mustang_report_payload(stdout)
    if not payload:
        return None
    try:
        root = etree.fromstring(payload, _secure_parser())
    except (etree.XMLSyntaxError, ValueError):
        return None
    if root is None or not isinstance(root.tag, str) or etree.QName(root).localname != "validation":
        return None

    def _summary(element: Any) -> str:
        if element is None:
            return ""
        node = element.find("summary")
        return (node.get("status") or "").strip().lower() if node is not None else ""

    status = _summary(root)
    if status not in MUSTANG_VERDICTS:
        return None
    part_status: dict[str, str] = {}
    for part in ("xml", "pdf"):
        element = root.find(part)
        if element is None or element.find("summary") is None:
            continue
        part_status[part] = _summary(element)
        if part_status[part] not in MUSTANG_VERDICTS:
            return None

    findings: list[dict[str, Any]] = []
    for section in ("xml", "pdf"):
        for container in root.findall(section):
            nodes = list(container.iter("error", "warning", "notice"))
            for node in nodes:
                findings.append(_mustang_finding(node, section))
            if section == "pdf" and not nodes:
                findings.extend(_pdfa_findings(container))
    top_messages = root.find("messages")
    if top_messages is not None:
        for node in top_messages.iter("error", "warning", "notice"):
            findings.append(_mustang_finding(node, "file"))

    profile_node = root.find("xml/info/profile")
    return {
        "status": status,
        "profile": (profile_node.text or "").strip() if profile_node is not None else "",
        "pdf_status": part_status.get("pdf", ""),
        "xml_status": part_status.get("xml", ""),
        "findings": findings,
    }


def _finding_line(finding: dict[str, Any]) -> str:
    rule = finding.get("rule_id") or ""
    text = finding.get("text") or ""
    return f"{rule}: {text}" if rule else text


def _stage(
    stage_id: str,
    status: str,
    reason: str = "",
    messages: list[str] | None = None,
    warnings: list[str] | None = None,
    infrastructure_error: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": stage_id,
        "status": status,
        "reason": reason,
        "messages": (messages or [])[:50],
        "warnings": (warnings or [])[:50],
    }
    if infrastructure_error:
        result["infrastructure_error"] = infrastructure_error
    return result


def _stderr(proc: subprocess.CompletedProcess[bytes], limit: int = 500) -> list[str]:
    message = proc.stderr.decode("utf-8", "ignore")[:limit].strip()
    return [message] if message else []


def _response_status(stages: list[dict[str, Any]]) -> int:
    errors = {stage.get("infrastructure_error") for stage in stages}
    if "timeout" in errors:
        return 504
    if errors - {"", None}:
        return 502
    return 200


# ── KoSIT ──────────────────────────────────────────────────────────────


def _out_of_time(stage_id: str, tool: str) -> dict[str, Any]:
    """A check that did not start because the request budget was used up."""
    logger.warning("%s: not started, the request time budget is used up", tool)
    return _stage(stage_id, "failed", f"{tool} did not run: the validation time budget was used up", infrastructure_error="timeout")


def _run_kosit(file_path: Path, scenario: str, budget: Budget | None = None) -> dict[str, Any]:
    specification_id = _specification_id(file_path)
    result = _run_kosit_stage(file_path, scenario, specification_id, budget)
    result["specification_id"] = specification_id
    result["profile_family"] = _profile_family(specification_id)
    return result


def _run_kosit_stage(file_path: Path, scenario: str, specification_id: str, budget: Budget | None = None) -> dict[str, Any]:
    logger.info("KoSIT: start scenario=%s file=%s", scenario, file_path.name)
    kosit_scenario = _kosit_scenario_for(specification_id)
    if scenario not in {"peppol", "peppol-bis", "peppol-bis-billing-3"}:
        if kosit_scenario == "":
            # The KoSIT configurations only match XRechnung 3.x, plain EN 16931
            # and Peppol BIS. Any other profile (Factur-X Basic/Extended, older
            # XRechnung) would be "rejected" for having no scenario — that says
            # nothing about the invoice, so the stage is not applicable.
            logger.info("KoSIT: not applicable for specification id %s", specification_id)
            return _stage(
                "kosit_schematron",
                "not_applicable",
                f"KoSIT provides no rule set for the specification identifier {specification_id}",
            )
        if kosit_scenario == "peppol-bis":
            scenario = "peppol-bis"
    if not KOSIT_JAR.is_file():
        logger.error("KoSIT: JAR not found at %s", KOSIT_JAR)
        return _stage("kosit_schematron", "failed", "KoSIT JAR not bundled", infrastructure_error="missing_artifact")
    config = _scenario_path(scenario, file_path)
    if config is None:
        # A rule set missing from the image says nothing about the invoice.
        logger.error("KoSIT: no scenarios.xml for scenario=%s", scenario)
        return _stage("kosit_schematron", "failed", "No scenarios.xml for requested profile", infrastructure_error="missing_artifact")
    timeout = (budget or Budget(JOB_BUDGET)).tool_timeout(KOSIT_TIMEOUT)
    if timeout is None:
        return _out_of_time("kosit_schematron", "KoSIT")

    out_dir = Path(tempfile.mkdtemp(prefix="kosit-", dir=TEMP_ROOT))
    try:
        try:
            proc = _run_tool(
                [
                    "java",
                    "-jar",
                    str(KOSIT_JAR),
                    "-s",
                    str(config),
                    "-r",
                    str(config.parent),
                    "-o",
                    str(out_dir),
                    "-h",
                    str(file_path),
                ],
                timeout,
            )
            if proc.stdout:
                logger.debug("KoSIT stdout: %s", proc.stdout.decode("utf-8", "ignore")[:2000])
            if proc.stderr:
                logger.debug("KoSIT stderr: %s", proc.stderr.decode("utf-8", "ignore")[:2000])
        except subprocess.TimeoutExpired:
            logger.warning("KoSIT: timeout after %ds", timeout)
            return _stage("kosit_schematron", "failed", "KoSIT validation timed out", infrastructure_error="timeout")
        except OSError as exc:
            logger.error("KoSIT: process start failed: %s", exc)
            return _stage("kosit_schematron", "failed", "KoSIT process could not be started", messages=[str(exc)[:300]], infrastructure_error="validator_process")

        report_xml_path = next(out_dir.glob("*-report.xml"), None)
        report_html_path = next(out_dir.glob("*-report.html"), None)
        if report_xml_path is None:
            logger.error("KoSIT: no report produced (exit %d) stderr=%s", proc.returncode, proc.stderr.decode("utf-8", "ignore")[:2000])
            return _stage(
                "kosit_schematron",
                "failed",
                f"KoSIT failed without a report (exit {proc.returncode})",
                messages=_stderr(proc),
                infrastructure_error="validator_process",
            )
        if report_xml_path.stat().st_size > MAX_REPORT_BYTES:
            logger.error("KoSIT: report exceeds %d bytes", MAX_REPORT_BYTES)
            return _stage("kosit_schematron", "failed", "KoSIT report exceeds the size limit", infrastructure_error="validator_process")
        tree = etree.parse(str(report_xml_path), _secure_parser())

        # ── KoSIT acceptance verdict ─────────────────────────────────────────
        # PRIMARY: the report's own verdict, rep:assessment/rep:accept or
        # rep:reject — the element the scenario's acceptMatch evaluates.
        # FALLBACK: the exit code (0 only when every document is acceptable).
        report_verdict = _kosit_report_verdict(tree)
        accepted_value = report_verdict if report_verdict is not None else proc.returncode == 0
        if report_verdict is not None and report_verdict != (proc.returncode == 0):
            logger.warning("KoSIT: report verdict %s disagrees with exit code %d — trusting the report", report_verdict, proc.returncode)
        _stdout_text = proc.stdout.decode("utf-8", "ignore")

        # Confirm via stdout summary for logging (helps cross-check exit code).
        _m = re.search(r'Acceptable:\s*(\d+)\s+Rejected:\s*(\d+)', _stdout_text, re.IGNORECASE)
        if _m:
            _n_accepted = int(_m.group(1))
            _n_rejected = int(_m.group(2))
            _stdout_verdict = _n_accepted > 0 and _n_rejected == 0
            logger.debug(
                "KoSIT: exit=%d stdout Acceptable=%d Rejected=%d → verdict=%s",
                proc.returncode, _n_accepted, _n_rejected, accepted_value,
            )
            if _stdout_verdict != accepted_value:
                logger.warning(
                    "KoSIT: exit code says %s but stdout summary says %s — trusting exit code",
                    accepted_value, _stdout_verdict,
                )
        else:
            logger.debug("KoSIT: exit=%d (no Acceptable/Rejected summary in stdout)", proc.returncode)

        # SVRL failed-assert messages (actual business rule violations from schematron).
        failed_assert_msgs: list[str] = []
        for node in tree.iter():
            if etree.QName(node).localname != "failed-assert":
                continue
            location = node.get("location") or node.get("id") or ""
            test = node.get("test") or ""
            # Collect text from all child elements that look like a human-readable description.
            text_parts: list[str] = []
            for child in node:
                local = etree.QName(child).localname
                if local in ("text", "diagnostic-reference", "description"):
                    t = (child.text or "").strip()
                    if t:
                        text_parts.append(t)
            text = " ".join(text_parts).strip() or (node.text or "").strip()
            parts: list[str] = []
            if text:
                parts.append(text)
            if location:
                parts.append(f"({location})")
            failed_assert_msgs.append(" ".join(parts) if parts else f"failed-assert at {location or 'unknown'}")

        # VARL messages: the findings of every validation step, with their
        # level. Errors go to `messages`, warnings to `warnings` — a warning
        # does not make the document unacceptable.
        varl_errors: list[str] = []
        varl_warnings: list[str] = []
        _varl_message_nodes = tree.findall(".//rep:message", KOSIT_NS)
        if not _varl_message_nodes:
            _varl_message_nodes = [
                n for n in tree.iter()
                if etree.QName(n).localname == "message" and n.get("level") is not None
            ]
        for message in _varl_message_nodes:
            text = " ".join("".join(message.itertext()).split())
            if not text:
                continue
            level = (message.get("level") or "").lower()
            if level in {"error", "fatal"}:
                varl_errors.append(text)
            elif level == "warning":
                varl_warnings.append(text)
        varl_msgs = varl_errors + varl_warnings

        # Prefer SVRL details; fall back to the VARL errors when assertions are empty.
        all_messages = failed_assert_msgs if failed_assert_msgs else varl_errors

        # Read report files to include as base64 so the PHP client can persist
        # them on disk and offer them as downloads — matching the local JAR behaviour.
        report_xml_b64 = ""
        report_html_b64 = ""
        try:
            if report_xml_path.is_file():
                report_xml_b64 = base64.b64encode(report_xml_path.read_bytes()).decode("ascii")
        except OSError:
            pass
        try:
            if report_html_path is not None and report_html_path.is_file() and report_html_path.stat().st_size <= MAX_REPORT_BYTES:
                report_html_b64 = base64.b64encode(report_html_path.read_bytes()).decode("ascii")
        except OSError:
            pass

        # The VARL <accepted> flag is the authoritative verdict issued by KoSIT.
        # SVRL failed-assert elements can exist for sub-rules (e.g. PEPPOL-EN16931
        # discipline checks) even when the document is accepted at the primary
        # EN16931 / XRechnung scenario level — do not let them override acceptance.
        status = "passed" if accepted_value else "failed"
        logger.info(
            "KoSIT: result=%s accepted=%s assertions=%d varl_msgs=%d html_report=%s",
            status, accepted_value, len(failed_assert_msgs), len(varl_msgs),
            "yes" if report_html_b64 else "no",
        )
        if failed_assert_msgs:
            for msg in failed_assert_msgs[:10]:
                logger.warning("KoSIT assert: %s", msg)
        result = _stage("kosit_schematron", status, messages=all_messages, warnings=varl_warnings)
        if report_xml_b64:
            result["report_xml_b64"] = report_xml_b64
        if report_html_b64:
            result["report_html_b64"] = report_html_b64
        return result
    except (OSError, etree.XMLSyntaxError) as exc:
        logger.error("KoSIT: report parse error: %s", exc)
        return _stage("kosit_schematron", "failed", "KoSIT report is not parseable", messages=[str(exc)[:300]], infrastructure_error="validator_process")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _kosit_report_verdict(tree: Any) -> bool | None:
    """Verdict a KoSIT report states: True (accept), False (reject), None (none found)."""
    for node in tree.iter():
        if etree.QName(node).localname != "assessment":
            continue
        for child in node:
            name = etree.QName(child).localname
            if name == "accept":
                return True
            if name == "reject":
                return False
    return None


# ── Mustang ────────────────────────────────────────────────────────────


def _run_mustang(file_path: Path, budget: Budget | None = None) -> dict[str, Any]:
    logger.info("Mustang: start file=%s", file_path.name)
    if not MUSTANG_JAR.is_file():
        logger.error("Mustang: JAR not found at %s", MUSTANG_JAR)
        return _stage("mustang_zugferd", "failed", "Mustang JAR not bundled", infrastructure_error="missing_artifact")
    timeout = (budget or Budget(JOB_BUDGET)).tool_timeout(MUSTANG_TIMEOUT)
    if timeout is None:
        return _out_of_time("mustang_zugferd", "Mustang")

    try:
        proc = _run_tool(
            [
                "java",
                "-Dfile.encoding=UTF-8",
                "-Dstdout.encoding=UTF-8",
                "-jar",
                str(MUSTANG_JAR),
                "--action",
                "validate",
                "--disable-file-logging",
                "--source",
                str(file_path),
            ],
            timeout,
        )
        if proc.stderr:
            logger.debug("Mustang stderr: %s", proc.stderr.decode("utf-8", "ignore")[:500])
    except subprocess.TimeoutExpired:
        logger.warning("Mustang: timeout after %ds", timeout)
        return _stage("mustang_zugferd", "failed", "Mustang validation timed out", infrastructure_error="timeout")
    except OSError as exc:
        logger.error("Mustang: process start failed: %s", exc)
        return _stage("mustang_zugferd", "failed", "Mustang process could not be started", messages=[str(exc)[:300]], infrastructure_error="validator_process")

    if getattr(proc, "stdout_truncated", False):
        logger.error("Mustang: report exceeds %d bytes", MAX_REPORT_BYTES)
        return _stage("mustang_zugferd", "failed", "Mustang report exceeds the size limit", infrastructure_error="validator_process")
    report = _parse_mustang_report(proc.stdout)
    if report is None:
        # No complete report with a stated verdict: the check is unavailable,
        # never passed.
        logger.error("Mustang: no complete report with a verdict (exit %d)", proc.returncode)
        return _stage(
            "mustang_zugferd",
            "failed",
            f"Mustang produced no complete validation report (exit {proc.returncode})",
            messages=_stderr(proc),
            infrastructure_error="validator_process",
        )
    stage = _mustang_stage_from_report(report)
    # The original report as base64, so the PHP client can offer it as a
    # download — matching the KoSIT/veraPDF stages and the local runner.
    stage["report_xml_b64"] = base64.b64encode(
        b'<?xml version="1.0" encoding="UTF-8"?>\n' + _mustang_report_payload(proc.stdout)
    ).decode("ascii")
    return stage


def _mustang_stage_from_report(report: dict[str, Any]) -> dict[str, Any]:
    """Map a parsed Mustang report onto a stage.

    Mustang already weighs rules by profile: XRechnung and Peppol rules that do
    not bind the declared profile arrive as <notice>, binding ones as <error> or
    <warning>. The verdict therefore follows the element, never the rule prefix.
    The exit code is not used — Mustang exits -1 for any invalid document.
    """
    findings = report["findings"]
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    notices = [f for f in findings if f["severity"] == "notice"]
    # An invalid XML or PDF part fails the document even where the overall
    # summary claims otherwise.
    part_invalid = "invalid" in {report.get("xml_status", ""), report.get("pdf_status", "")}
    if errors or report["status"] == "invalid" or part_invalid:
        status = "failed"
    elif warnings:
        status = "warning"
    else:
        status = "passed"
    logger.info(
        "Mustang: result=%s profile=%s errors=%d warnings=%d notices=%d",
        status, report["profile"], len(errors), len(warnings), len(notices),
    )
    reason = "Mustang rejected the document" if status == "failed" and not errors else ""
    result = _stage(
        "mustang_zugferd",
        status,
        reason,
        messages=[_finding_line(f) for f in errors],
        warnings=[_finding_line(f) for f in warnings],
    )
    result["notices"] = [_finding_line(f) for f in notices][:50]
    result["findings"] = findings[:100]
    result["profile"] = report["profile"]
    result["profile_family"] = _profile_family(report["profile"])
    result["pdf_status"] = report["pdf_status"]
    return result


# ── veraPDF ────────────────────────────────────────────────────────────


def _run_verapdf(pdf_path: Path, budget: Budget | None = None) -> dict[str, Any]:
    logger.info("veraPDF: start file=%s", pdf_path.name)
    if not VERAPDF_BIN.is_file():
        logger.error("veraPDF: binary not found at %s", VERAPDF_BIN)
        return _stage("pdfa3b", "failed", "veraPDF not installed in container", infrastructure_error="missing_artifact")
    timeout = (budget or Budget(JOB_BUDGET)).tool_timeout(VERAPDF_TIMEOUT)
    if timeout is None:
        return _out_of_time("pdfa3b", "veraPDF")

    try:
        proc = _run_tool([str(VERAPDF_BIN), "-f", "3b", "--format", "xml", str(pdf_path)], timeout)
        if proc.stderr:
            logger.debug("veraPDF stderr: %s", proc.stderr.decode("utf-8", "ignore")[:500])
    except subprocess.TimeoutExpired:
        logger.warning("veraPDF: timeout after %ds", timeout)
        return _stage("pdfa3b", "failed", "veraPDF validation timed out", infrastructure_error="timeout")
    except OSError as exc:
        logger.error("veraPDF: process start failed: %s", exc)
        return _stage("pdfa3b", "failed", "veraPDF process could not be started", messages=[str(exc)[:300]], infrastructure_error="validator_process")

    if getattr(proc, "stdout_truncated", False):
        logger.error("veraPDF: report exceeds %d bytes", MAX_REPORT_BYTES)
        return _stage("pdfa3b", "failed", "veraPDF report exceeds the size limit", infrastructure_error="validator_process")
    if not proc.stdout:
        logger.error("veraPDF: no output (exit %d) stderr=%s", proc.returncode, proc.stderr.decode("utf-8", "ignore")[:300])
        return _stage("pdfa3b", "failed", f"veraPDF failed without a report (exit {proc.returncode})", messages=_stderr(proc, 300), infrastructure_error="validator_process")
    payload = _verapdf_report_payload(proc.stdout)
    try:
        root = etree.fromstring(payload, _secure_parser())
    except etree.XMLSyntaxError as exc:
        logger.error("veraPDF: report parse error: %s", exc)
        return _stage("pdfa3b", "failed", "veraPDF report is not parseable", messages=[str(exc)[:300]], infrastructure_error="validator_process")

    reports = _elements(root, "validationReport")
    if not reports:
        stage = _verapdf_stage_without_validation(root)
        if not stage.get("infrastructure_error"):
            stage["report_xml_b64"] = base64.b64encode(payload).decode("ascii")
        return stage

    # isCompliant is an *attribute* of <validationReport>, not a child element.
    # The previous code searched for an element named "isCompliant" which never
    # exists, causing compliant to always be False (false-positive failure).
    compliant = any(node.get("isCompliant", "").lower() == "true" for node in reports)
    messages: list[str] = []
    if not compliant:
        for rule in _elements(root, "rule"):
            status = rule.get("status") or rule.findtext("status", "")
            if status.upper() == "FAILED":
                clause = rule.get("clause") or rule.findtext("clause", "")
                test = rule.get("testNumber") or rule.findtext("testNumber", "")
                messages.append(f"clause {clause} test {test} failed".strip())

    vp_status = "passed" if compliant else "failed"
    logger.info("veraPDF: result=%s compliant=%s failed_rules=%d", vp_status, compliant, len(messages))
    if messages:
        for msg in messages[:5]:
            logger.warning("veraPDF rule: %s", msg)

    result = _stage("pdfa3b", vp_status, messages=messages)
    # Include the veraPDF XML report as base64 so the PHP client can persist
    # it on disk and offer it as a download — matching the local binary behaviour.
    result["report_xml_b64"] = base64.b64encode(payload).decode("ascii")
    return result


def _elements(root: Any, name: str) -> list[Any]:
    """Elements of a report by local name, whatever their namespace."""
    return [node for node in root.iter() if isinstance(node.tag, str) and etree.QName(node).localname == name]


def _verapdf_stage_without_validation(root: Any) -> dict[str, Any]:
    """A veraPDF report without a validation report.

    veraPDF either could not read the PDF, which is a verdict about the file,
    or stopped without a result (out of memory, an internal error), which
    judges nothing.
    """
    exceptions = _elements(root, "taskException")
    kind = (exceptions[0].get("type") or "").upper() if exceptions else ""
    message = " ".join("".join(node.itertext()).strip() for node in _elements(exceptions[0], "exceptionMessage")) if exceptions else ""
    if kind == "PARSE":
        reason = f"veraPDF could not read the PDF: {message}".strip()
        logger.info("veraPDF: result=failed, the PDF could not be read")
        return _stage("pdfa3b", "failed", reason, messages=[reason])
    out_of_memory = any((node.get("outOfMemory") or "0") != "0" for node in _elements(root, "batchSummary"))
    detail = message or ("out of memory" if out_of_memory else "no validation report")
    logger.error("veraPDF: no result: %s", detail)
    return _stage("pdfa3b", "failed", f"veraPDF stopped without a result: {detail}"[:300], infrastructure_error="validator_process")


def _verapdf_report_payload(stdout: bytes) -> bytes:
    """The XML report veraPDF writes to stdout, without lines printed around it."""
    start = stdout.find(b"<?xml")
    if start < 0:
        start = stdout.find(b"<report")
    if start < 0:
        return stdout
    end = stdout.rfind(b"</report>")
    return stdout[start : end + len(b"</report>")] if end > start else stdout[start:]


# ── Hybrid PDF: embedded XML vs. the separately generated XML ──────────


class EmbeddedXmlTooLarge(Exception):
    """The XML attached to a PDF unpacks beyond EMBEDDED_XML_MAX_BYTES."""


_STREAM_START = re.compile(rb"stream\r?\n")
# A direct /Length; "/Length 12 0 R" points elsewhere and is not taken.
_STREAM_LENGTH = re.compile(rb"/Length\s+(\d+)\b(?!\s+\d+\s+R)")


def _stream_payload(raw: bytes, start: int, end: int, dictionary: bytes) -> bytes:
    """The bytes of a stream between its `stream` line and `endstream`.

    A direct /Length is taken when only whitespace follows it, as a PDF
    reader reads the stream by its length. Without one, only the last byte
    is dropped when it is a CR or LF: the end-of-line marker a writer puts in
    front of `endstream`. Compressed data may itself end in a CR or LF byte,
    which belongs to the stream; a CR left over from a CRLF marker comes
    after the end of every encoding the scan decodes and changes nothing.
    """
    body = raw[start:end]
    length = _STREAM_LENGTH.search(dictionary)
    if length is not None:
        size = int(length.group(1))
        if size <= len(body) and not body[size:].strip(b"\r\n\t\f\x00 "):
            return body[:size]
    return body[:-1] if body.endswith((b"\n", b"\r")) else body


def _embedded_xml_bytes(pdf_path: Path) -> bytes | None:
    """The first XML attached to a hybrid PDF, or None (see _embedded_xmls)."""
    return next(_embedded_xmls(pdf_path), None)


def _embedded_xmls(pdf_path: Path):  # noqa: ANN202 - generator of bytes
    """Best-effort extraction of the XML documents attached to a hybrid PDF.

    Walks the raw PDF for embedded-file streams instead of pulling in a PDF
    library: the container ships no such dependency, and the result feeds an
    advisory cross-check and the DOCTYPE check, not a verdict. Returns None
    when nothing XML-shaped can be recovered — the caller then reports
    "unknown" rather than a mismatch.

    The walk visits every stream once, embedded files before other XML-ish
    streams, and looks into EMBEDDED_XML_MAX_CANDIDATES of them at most. A
    stream is unpacked in full only when its first bytes look like an
    invoice; everything unpacked from one PDF, cut-off streams included,
    counts against one EMBEDDED_XML_MAX_BYTES.

    Raises EmbeddedXmlTooLarge when the attachments unpack beyond that limit.
    """
    try:
        raw = pdf_path.read_bytes()
    except OSError:
        return

    attachments: list[tuple[int, int]] = []
    others: list[tuple[int, int]] = []
    position = 0
    while True:
        match = _STREAM_START.search(raw, position)
        if match is None:
            break
        end = raw.find(b"endstream", match.end())
        if end == -1:
            break
        position = end + len(b"endstream")
        header = raw[max(0, match.start() - 600):match.start()]
        if b"/EmbeddedFile" in header:
            attachments.append((match.end(), end))
        elif b"xml" in header.lower():
            others.append((match.end(), end))

    remaining = EMBEDDED_XML_MAX_BYTES
    for start, end in (attachments + others)[:EMBEDDED_XML_MAX_CANDIDATES]:
        payload = _stream_payload(raw, start, end, _stream_dictionary(raw, start))
        if _looks_like_xml(payload):
            yield payload
            continue
        try:
            head = zlib.decompressobj().decompress(payload, 1024)
        except zlib.error:
            continue
        if not _looks_like_xml(head):
            continue
        unpacked, produced = _inflate_counted(payload, remaining)
        remaining -= produced
        if unpacked is not None:
            yield unpacked


def _inflate(payload: bytes, limit: int) -> bytes | None:
    """Unpack a complete FlateDecode stream of at most `limit` bytes.

    Returns None for a broken or cut-off stream. Unpacking stops at `limit`
    and raises EmbeddedXmlTooLarge, so memory stays bounded whatever the
    stream claims to hold.
    """
    return _inflate_counted(payload, limit)[0]


def _inflate_counted(payload: bytes, limit: int) -> tuple[bytes | None, int]:
    """_inflate(), together with the bytes it unpacked on the way."""
    inflater = zlib.decompressobj()
    try:
        unpacked = inflater.decompress(payload, max(limit, 1))
    except zlib.error:
        return None, 0
    if inflater.unconsumed_tail or len(unpacked) > limit:
        raise EmbeddedXmlTooLarge
    if not inflater.eof:
        return None, len(unpacked)
    return unpacked, len(unpacked)


class _PdfScanRefused(Exception):
    """A stream of the PDF could not be checked completely."""


# Filter names (and their abbreviations) of streams whose decoded bytes are
# image data an XML parser never reads; the scan stops decoding there.
_IMAGE_FILTERS = {"DCTDecode", "DCT", "JPXDecode", "CCITTFaxDecode", "CCF", "JBIG2Decode"}
_FILTER_NAMES = {"Fl": "FlateDecode", "AHx": "ASCIIHexDecode", "A85": "ASCII85Decode", "RL": "RunLengthDecode", "LZW": "LZWDecode"}
_PDF_NAME = re.compile(rb"/([A-Za-z0-9]+)")


def _stream_dictionary(raw: bytes, stream_start: int) -> bytes:
    """The dictionary in front of a stream keyword: from its `obj` on, at most 4 KiB."""
    window = raw[max(0, stream_start - 4096):stream_start]
    obj = window.rfind(b"obj")
    return window[obj + 3:] if obj != -1 else window


def _stream_filters(dictionary: bytes) -> list[str]:
    """Filter names of a stream dictionary; raises _PdfScanRefused for an indirect filter."""
    match = re.search(rb"/Filter\s*(\[[^\]]*\]|/[A-Za-z0-9]+|\d+\s+\d+\s+R)", dictionary)
    if match is None:
        return []
    value = match.group(1)
    if value[:1].isdigit():
        raise _PdfScanRefused
    return [_FILTER_NAMES.get(name.decode(), name.decode()) for name in _PDF_NAME.findall(value)]


def _stream_predictor(dictionary: bytes) -> dict[str, int]:
    """Predictor parameters of a stream dictionary; Predictor 1 means none."""
    if re.search(rb"/DecodeParms\s*\d+\s+\d+\s+R", dictionary):
        raise _PdfScanRefused
    values = {"Predictor": 1, "Colors": 1, "BitsPerComponent": 8, "Columns": 1}
    for key in values:
        found = re.search(rb"/" + key.encode() + rb"\s+(\d+)", dictionary)
        if found is not None:
            values[key] = int(found.group(1))
    return values


class _ScanBudget:
    """Decoded bytes the scan of one PDF may still produce."""

    def __init__(self, limit: int) -> None:
        self.left = limit

    def take(self, count: int) -> None:
        self.left -= count
        if self.left < 0:
            raise _PdfScanRefused


def _scan_flate(data: bytes, budget: _ScanBudget) -> bool:
    """Inflates a stream in chunks and looks for markers without keeping it; True on a marker.

    A stream that does not end within its bytes is refused: the scan would
    not see the rest a PDF reader decodes.
    """
    inflater = zlib.decompressobj()
    tail = b""
    pending = data
    try:
        while True:
            chunk = inflater.decompress(pending, 1 << 20)
            pending = inflater.unconsumed_tail
            budget.take(len(chunk))
            window = tail + chunk
            if _has_dtd_marker(window):
                return True
            tail = window[-_DTD_MARKER_OVERLAP:]
            if inflater.eof:
                return False
            if not pending:
                raise _PdfScanRefused
    except zlib.error as error:
        raise _PdfScanRefused from error


def _inflate_for_scan(data: bytes, budget: _ScanBudget) -> bytes:
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, max(budget.left, 0) + 1)
    except zlib.error as error:
        raise _PdfScanRefused from error
    budget.take(len(out))
    if not inflater.eof:
        raise _PdfScanRefused
    return out


def _ascii_hex(data: bytes) -> bytes:
    end = data.find(b">")
    if end == -1:
        raise _PdfScanRefused
    digits = re.sub(rb"\s+", b"", data[:end])
    if len(digits) % 2:
        digits += b"0"
    try:
        return bytes.fromhex(digits.decode("ascii"))
    except ValueError as error:
        raise _PdfScanRefused from error


def _ascii85(data: bytes) -> bytes:
    end = data.find(b"~>")
    if end == -1:
        raise _PdfScanRefused
    body = re.sub(rb"\s+", b"", data[:end])
    if body.startswith(b"<~"):
        body = body[2:]
    try:
        return base64.a85decode(body)
    except ValueError as error:
        raise _PdfScanRefused from error


def _run_length(data: bytes) -> bytes:
    out = bytearray()
    index = 0
    while index < len(data):
        length = data[index]
        index += 1
        if length == 128:
            return bytes(out)
        if length < 128:
            out += data[index:index + length + 1]
            index += length + 1
        else:
            out += data[index:index + 1] * (257 - length)
            index += 1
    raise _PdfScanRefused


def _unpredict(data: bytes, params: dict[str, int]) -> bytes:
    """Reverses a PNG or TIFF predictor, as a PDF reader applies it after Flate."""
    predictor = params["Predictor"]
    bits = params["Colors"] * params["BitsPerComponent"]
    pixel = max(1, (bits + 7) // 8)
    row = (params["Columns"] * bits + 7) // 8
    if row <= 0:
        raise _PdfScanRefused
    if predictor == 2:
        if params["BitsPerComponent"] != 8:
            raise _PdfScanRefused
        out = bytearray(data)
        for start in range(0, len(out), row):
            for index in range(start + pixel, min(start + row, len(out))):
                out[index] = (out[index] + out[index - pixel]) & 0xFF
        return bytes(out)
    if predictor < 10:
        raise _PdfScanRefused
    out = bytearray()
    previous = bytearray(row)
    for start in range(0, len(data), row + 1):
        kind = data[start]
        line = bytearray(data[start + 1:start + 1 + row].ljust(row, b"\x00"))
        for index in range(row):
            left = line[index - pixel] if index >= pixel else 0
            up = previous[index]
            corner = previous[index - pixel] if index >= pixel else 0
            if kind == 1:
                line[index] = (line[index] + left) & 0xFF
            elif kind == 2:
                line[index] = (line[index] + up) & 0xFF
            elif kind == 3:
                line[index] = (line[index] + ((left + up) >> 1)) & 0xFF
            elif kind == 4:
                estimate = left + up - corner
                best = min((abs(estimate - left), 0, left), (abs(estimate - up), 1, up), (abs(estimate - corner), 2, corner))[2]
                line[index] = (line[index] + best) & 0xFF
            elif kind != 0:
                raise _PdfScanRefused
        out += line
        previous = line
    return bytes(out)


def _stream_declares_dtd(data: bytes, filters: list[str], params: dict[str, int], budget: _ScanBudget) -> bool:
    """True when the stream, raw or decoded as a PDF reader decodes it, carries a marker."""
    if _has_dtd_marker(data):
        return True
    if not filters:
        return False
    predicted = params["Predictor"] > 1
    if filters == ["FlateDecode"] and not predicted:
        return _scan_flate(data, budget)
    if predicted and filters != ["FlateDecode"]:
        raise _PdfScanRefused
    decoded = data
    for name in filters:
        if name in _IMAGE_FILTERS:
            break
        if name == "FlateDecode":
            decoded = _inflate_for_scan(decoded, budget)
            if predicted:
                decoded = _unpredict(decoded, params)
        elif name == "ASCIIHexDecode":
            decoded = _ascii_hex(decoded)
        elif name == "ASCII85Decode":
            decoded = _ascii85(decoded)
        elif name == "RunLengthDecode":
            decoded = _run_length(decoded)
        else:
            # LZW (forbidden in PDF/A), Crypt and unknown filters.
            raise _PdfScanRefused
        budget.take(len(decoded))
        if _has_dtd_marker(decoded):
            return True
    return False


def _pdf_scan_verdicts(pdf_path: Path) -> dict[str, str]:
    """Stages a PDF fails because one of its streams declares a DTD or cannot be checked.

    Mustang reads the attached XML and the XMP metadata, veraPDF the XMP
    metadata, with Java XML parsers. Unlike _embedded_xmls(), which looks for
    the invoice, this scan reads every stream of the file: raw, and decoded
    with the filters a PDF reader applies (Flate with its predictors, ASCII hex,
    ASCII85, run length), whatever the stream declares itself to be. A marker
    in a stream typed as an embedded file fails the ZUGFeRD check; one
    anywhere else fails both PDF checks. An encrypted PDF, a filter the scan
    cannot decode, a stream that does not end within its bytes or a PDF that
    unpacks beyond PDF_SCAN_MAX_BYTES fails both: the scan could not see what
    the tools would read.
    """
    both = {"mustang_zugferd": PDF_DOCTYPE_REFUSED, "pdfa3b": PDF_DOCTYPE_REFUSED}
    unchecked = {"mustang_zugferd": PDF_UNCHECKABLE_REFUSED, "pdfa3b": PDF_UNCHECKABLE_REFUSED}
    try:
        raw = pdf_path.read_bytes()
    except OSError:
        return unchecked
    if re.search(rb"/Encrypt\b", raw):
        return unchecked

    budget = _ScanBudget(PDF_SCAN_MAX_BYTES)
    attachment_hit = False
    attributed = False
    position = 0
    try:
        while True:
            match = _STREAM_START.search(raw, position)
            if match is None:
                break
            end = raw.find(b"endstream", match.end())
            if end == -1:
                end = len(raw)
            position = end + len(b"endstream")
            dictionary = _stream_dictionary(raw, match.start())
            data = _stream_payload(raw, match.end(), end, dictionary)
            if _stream_declares_dtd(data, _stream_filters(dictionary), _stream_predictor(dictionary), budget):
                if re.search(rb"/Type\s*/EmbeddedFile\b", dictionary):
                    attachment_hit = True
                    attributed = attributed or _has_dtd_marker(data)
                else:
                    return both
    except _PdfScanRefused:
        return unchecked
    # Bytes outside every stream the walk recognised (a stream cut short by a
    # stray "endstream", an unusual keyword layout) are read as they are.
    if _has_dtd_marker(raw) and not attributed:
        return both
    if attachment_hit:
        return {"mustang_zugferd": PDF_DOCTYPE_REFUSED}
    return {}


def _looks_like_xml(payload: bytes) -> bool:
    head = payload[:400].lstrip()
    if not head.startswith(b"<"):
        return False
    lowered = head.lower()
    if lowered.startswith(b"<?xpacket") or lowered.startswith(b"<x:xmpmeta"):
        # The PDF's XMP metadata names the invoice too, but is not the invoice.
        return False
    return b"<?xml" in lowered or b"invoice" in lowered or b"crossindustry" in lowered


def _xml_fingerprint(payload: bytes) -> str | None:
    """Whitespace-insensitive hash of an XML document.

    The embedded copy and the separately written file differ in indentation and
    line endings even when they carry identical content, so the hash covers
    element names (with their namespace), sorted attributes and text with
    surrounding whitespace stripped; comments and processing instructions do
    not count. The document is read as a stream and every element is dropped
    once it is hashed, so memory stays small whatever the document's size.
    Unparseable input falls back to collapsing runs of whitespace.
    """
    digest = hashlib.sha256()

    def put(marker: bytes, value: str) -> None:
        data = value.encode("utf-8", "surrogatepass")
        digest.update(marker + len(data).to_bytes(8, "big") + data)

    # Text of an element and the tail behind it are complete only at the
    # next parser event, so both are hashed then.
    opened = None
    ended = None
    try:
        for event, element in etree.iterparse(
            io.BytesIO(payload),
            events=("start", "end"),
            remove_comments=True,
            remove_pis=True,
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        ):
            if opened is not None:
                put(b"T", (opened.text or "").strip())
                opened = None
            if ended is not None:
                put(b"L", (ended.tail or "").strip())
                parent = ended.getparent()
                if parent is not None:
                    parent.remove(ended)
                ended = None
            if event == "start":
                put(b"S", element.tag)
                for name, value in sorted(element.attrib.items()):
                    put(b"A", name)
                    put(b"V", value)
                opened = element
            else:
                put(b"E", "")
                ended = element
    except (etree.XMLSyntaxError, ValueError):
        stripped = re.sub(rb"\s+", b" ", payload).strip()
        if not stripped:
            return None
        return hashlib.sha256(stripped).hexdigest()
    return digest.hexdigest()


def _embedded_xml_matches(pdf_path: Path, xml_path: Path) -> bool | None:
    """True/False when both XMLs could be read, None when the check is moot."""
    try:
        embedded = _embedded_xml_bytes(pdf_path)
    except EmbeddedXmlTooLarge:
        return None
    if embedded is None:
        return None
    try:
        separate = xml_path.read_bytes()
    except OSError:
        return None
    embedded_hash = _xml_fingerprint(embedded)
    separate_hash = _xml_fingerprint(separate)
    if embedded_hash is None or separate_hash is None:
        return None
    return embedded_hash == separate_hash


def _mustang_input(kind: str, upload: Path, xml_upload: Path | None) -> Path:
    """The file Mustang judges: the upload, or the XML sent next to a plain PDF.

    Mustang expects ZUGFeRD metadata and an attached invoice in every PDF. An
    XRechnung is an XML file; the PDF next to it is only its readable copy and
    would fail a valid invoice.
    """
    if kind == "pdf" and xml_upload is not None and _embedded_xml_bytes(upload) is None:
        return xml_upload
    return upload


# ── HTTP ───────────────────────────────────────────────────────────────


# ── Provenance ─────────────────────────────────────────────────────────
#
# Every verdict names what produced it: the tool versions and rule-set
# releases the image build pinned (manifest.json) and a hash over the rule
# files as they lie in the container. The plugin keys stored verdicts on the
# fingerprint, so an update behind the same URL (a new image, or scenarios
# replaced in a mounted volume) turns earlier verdicts into historic ones
# instead of letting them pass for the current setup. Nothing here is guessed:
# a field the manifest lacks stays empty and the manifest is "incomplete" or
# "missing".

PROVENANCE_TOOLS = ("kosit", "mustang", "verapdf")
_RULES_CACHE: dict[str, Any] = {"signature": None, "sha256": ""}
_RULES_LOCK = threading.Lock()


def _rule_files(scenarios_dir: Path) -> list[Path]:
    if not scenarios_dir.is_dir():
        return []
    return sorted(p for p in scenarios_dir.rglob("*") if p.is_file())


def _rules_sha256(scenarios_dir: Path) -> str:
    """SHA-256 over every rule file (relative path and content), '' without any.

    The content is hashed again only when a file was added, removed or touched
    since the last call; otherwise the stat signature answers.
    """
    files = _rule_files(scenarios_dir)
    if not files:
        return ""
    signature = hashlib.sha256()
    for path in files:
        stat = path.stat()
        signature.update(f"{path.relative_to(scenarios_dir).as_posix()}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    key = f"{scenarios_dir}|{signature.hexdigest()}"
    with _RULES_LOCK:
        if _RULES_CACHE["signature"] == key:
            return str(_RULES_CACHE["sha256"])
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(scenarios_dir).as_posix().encode() + b"\0")
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 16), b""):
                digest.update(block)
        digest.update(b"\n")
    value = digest.hexdigest()
    with _RULES_LOCK:
        _RULES_CACHE["signature"] = key
        _RULES_CACHE["sha256"] = value
    return value


def _read_manifest(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _provenance(root: Path | None = None) -> dict[str, Any]:
    """What produced this container's verdicts; see the section comment."""
    base = root if root is not None else ROOT
    manifest = _read_manifest(base / "manifest.json")
    raw = manifest or {}
    tools_raw = raw.get("tools") if isinstance(raw.get("tools"), dict) else {}
    tools = {name: str(tools_raw.get(name, "") or "") for name in PROVENANCE_TOOLS}
    scenarios_raw = raw.get("scenarios") if isinstance(raw.get("scenarios"), dict) else {}
    scenarios = {
        name: {key: str(value) for key, value in entry.items() if isinstance(value, (str, int))}
        for name, entry in scenarios_raw.items()
        if isinstance(entry, dict)
    }
    rules = _rules_sha256(base / "scenarios")
    image = str(raw.get("image", "") or "")
    if manifest is None:
        state = "missing"
    elif all(tools.values()) and scenarios and rules:
        state = "complete"
    else:
        state = "incomplete"
    identity = {"tools": tools, "scenarios": scenarios, "rules_sha256": rules, "image": image, "manifest": state}
    return {
        "source": "remote",
        "manifest": state,
        "tools": tools,
        "scenarios": scenarios,
        "rules_sha256": rules,
        "image": image,
        "contract_version": CONTRACT_VERSION,
        "fingerprint": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
    }


def _tools_present() -> bool:
    return all((KOSIT_JAR.is_file(), MUSTANG_JAR.is_file(), VERAPDF_BIN.is_file(), SCENARIOS_XR.is_file(), SCENARIOS_PEPPOL.is_file()))


def _ready() -> bool:
    """The bare readiness of /health: a few file checks, nothing more."""
    return _tools_present() and _auth_mode() != "missing_token" and shutil.which("java") is not None


def _health_payload() -> dict[str, Any]:
    """Readiness without customer data.

    `ok` is the validator's readiness: its tools are present and the routes
    can be used (a token is set, or development mode is explicit). OCR needs
    other binaries and is reported apart from it in `ocr_ready`.
    """
    tools = _tools_present()
    tesseract = shutil.which("tesseract") is not None
    pdftoppm = shutil.which("pdftoppm") is not None
    auth = _auth_mode()
    return {
        "contract_version": CONTRACT_VERSION,
        "ok": tools and auth != "missing_token",
        "auth": auth,
        "java": shutil.which("java") is not None,
        "kosit_jar": KOSIT_JAR.is_file(),
        "mustang_jar": MUSTANG_JAR.is_file(),
        "verapdf": VERAPDF_BIN.is_file(),
        "scenarios_xrechnung": SCENARIOS_XR.is_file(),
        "scenarios_peppol_bis": SCENARIOS_PEPPOL.is_file(),
        "job_budget_seconds": JOB_BUDGET,
        "tesseract": tesseract,
        "pdftoppm": pdftoppm,
        "ocr_ready": tesseract and pdftoppm,
        "provenance": _provenance(),
    }


# ── OCR ────────────────────────────────────────────────────────────────


class OcrInputError(Exception):
    """The upload cannot be read for OCR; carries the API error code and status."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class OcrToolFailed(Exception):
    """A tool exited with an error; the detail is logged, never returned."""


def _png_size(head: bytes) -> list[tuple[int, int]] | None:
    if len(head) < 24 or head[12:16] != b"IHDR":
        return None
    return [struct.unpack(">II", head[16:24])]


def _jpeg_size(head: bytes) -> list[tuple[int, int]] | None:
    """Size from the first frame header (SOFn) of a JPEG."""
    position = 2
    while position + 4 <= len(head):
        if head[position] != 0xFF:
            return None
        marker = head[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
            position += 2
            continue
        length = struct.unpack(">H", head[position + 2 : position + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC}:
            if position + 9 > len(head):
                return None
            height, width = struct.unpack(">HH", head[position + 5 : position + 9])
            return [(width, height)]
        if length < 2:
            return None
        position += 2 + length
    return None


def _tiff_sizes(data: bytes) -> list[tuple[int, int]] | None:
    """(width, height) of every page of a classic TIFF; None when unreadable."""
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if order is None or struct.unpack(order + "H", data[2:4])[0] != 42:
        return None
    pages: list[tuple[int, int]] = []
    offset = struct.unpack(order + "I", data[4:8])[0]
    seen: set[int] = set()
    while offset:
        if offset in seen or offset + 2 > len(data) or len(pages) > OCR_MAX_PAGES:
            return pages if len(pages) > OCR_MAX_PAGES else None
        seen.add(offset)
        count = struct.unpack(order + "H", data[offset : offset + 2])[0]
        end = offset + 2 + count * 12
        if end + 4 > len(data):
            return None
        width = height = 0
        for entry in range(offset + 2, end, 12):
            tag, kind = struct.unpack(order + "HH", data[entry : entry + 4])
            if tag not in {256, 257}:
                continue
            value = struct.unpack(order + "H", data[entry + 8 : entry + 10])[0] if kind == 3 else struct.unpack(order + "I", data[entry + 8 : entry + 12])[0]
            if tag == 256:
                width = value
            else:
                height = value
        if not width or not height:
            return None
        pages.append((width, height))
        offset = struct.unpack(order + "I", data[end : end + 4])[0]
    return pages or None


def _image_pages(image_path: Path) -> list[tuple[int, int]] | None:
    """Page sizes of a PNG, JPEG or TIFF upload; None for anything else.

    The whole upload is read (it is within the upload limit): a JPEG may carry
    its frame header behind large metadata segments, a TIFF its pages anywhere.
    """
    try:
        data = image_path.read_bytes()
    except OSError:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _png_size(data)
    if data.startswith(b"\xff\xd8"):
        return _jpeg_size(data)
    if data[:4] in {b"II*\x00", b"MM\x00*"}:
        return _tiff_sizes(data)
    return None


def _check_image(image_path: Path) -> None:
    """Refuse an image tesseract would have to decode beyond the limits."""
    try:
        pages = _image_pages(image_path)
    except struct.error:
        pages = None
    if not pages:
        raise OcrInputError("unsupported_image", "the image is no PNG, JPEG or TIFF that could be read", 415)
    if len(pages) > OCR_MAX_PAGES:
        raise OcrInputError("image_too_large", f"the image has more than {OCR_MAX_PAGES} pages", 413)
    if any(width * height > OCR_MAX_IMAGE_PIXELS for width, height in pages):
        raise OcrInputError("image_too_large", f"an image page exceeds {OCR_MAX_IMAGE_PIXELS} pixels", 413)


def _ocr_tool(cmd: list[str], budget: Budget, stdout_limit: int) -> ToolRun:
    """Run one OCR tool on what is left of the request budget."""
    timeout = budget.tool_timeout(OCR_TIMEOUT)
    if timeout is None:
        raise BudgetExhausted
    proc = _run_tool(cmd, timeout, stdout_limit=stdout_limit)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "ignore")[:300].strip()
        raise OcrToolFailed(f"{cmd[0]} exited {proc.returncode}: {detail}")
    return proc


# A total of the receipt opening a line ("Summe", "Total", "Gesamtbetrag"),
# as the receipt parser of the plugin reads it.
_TOTAL_LINE = re.compile(
    r"^(?:(?:rechnungs|gesamt|brutto|end|zahlungs|zahl)[ \t]*-?[ \t]*betrag"
    r"|(?:gesamt|brutto|end|rechnungs)[ \t]*-?[ \t]*summe|summe[ \t]+brutto|gesamt[ \t]+brutto|gesamt|brutto"
    r"|grand[ \t]+total|invoice[ \t]+total|total[ \t]+(?:amount|due|gross|sum)|total|amount[ \t]+due"
    r"|balance[ \t]+due|zu[ \t]+zahlen(?:der[ \t]+betrag)?|summe)(?![^\W\d_])",
    re.IGNORECASE,
)
# An amount: "1.234,56", "1 234,56", "12,50", "1,234.56", "12.50".
_AMOUNT = re.compile(r"(?<![\d.,])(?:\d{1,3}(?:[. ]\d{3})+,\d{2}|\d+,\d{2}|\d{1,3}(?:,\d{3})+\.\d{2}|\d+\.\d{2})(?![.,]?\d)")


def _lost_total_amounts(text: str) -> bool:
    """Whether a line opens with a total and holds no amount, while no amount
    stands alone on the line after it: the reading lost the column of amounts.
    """
    lines = [line.strip() for line in text.replace("\f", "\n").splitlines() if line.strip()]
    for no, line in enumerate(lines):
        if not _TOTAL_LINE.match(line) or _AMOUNT.search(line):
            continue
        following = lines[no + 1] if no + 1 < len(lines) else ""
        if not _AMOUNT.search(following) or re.search(r"[^\W\d_]{3,}", following):
            return True
    return False


def _run_tesseract_image(image_path: Path, lang: str, budget: Budget | None = None) -> str:
    """Run tesseract on a single image file; returns extracted UTF-8 text.

    Page segmentation mode 4 reads the page as one column of lines of
    varying size: a table row of an invoice stays one line (description,
    quantity, price, total) instead of being split into column blocks.

    On a photo of a till receipt lying on a dark surface, mode 4 can drop
    the right-hand column of amounts ("SUMME EUR" without its amount). The
    page is then read once more as one block of text (mode 6), on what is
    left of the same budget. A photographed invoice can also have the
    amounts of its totals listed as a column of their own. The block reading
    is kept when it holds more amounts, or as many while every total keeps
    its amount. The local Tesseract driver of the plugin reads the same way.
    """
    budget = budget or Budget(OCR_TIMEOUT)
    proc = _ocr_tool(
        ["tesseract", str(image_path), "stdout", "-l", lang, "--psm", "4"],
        budget,
        OCR_MAX_TEXT_BYTES,
    )
    text = proc.stdout.decode("utf-8", "ignore")
    if not _lost_total_amounts(text):
        return text
    try:
        block = _ocr_tool(
            ["tesseract", str(image_path), "stdout", "-l", lang, "--psm", "6"],
            budget,
            OCR_MAX_TEXT_BYTES,
        ).stdout.decode("utf-8", "ignore")
    except (BudgetExhausted, OcrToolFailed, subprocess.TimeoutExpired, OSError):
        return text
    found, first = len(_AMOUNT.findall(block)), len(_AMOUNT.findall(text))
    if found > first or (found == first and not _lost_total_amounts(block)):
        return block
    return text


def _ocr_pdf(pdf_path: Path, work_dir: Path, lang: str, budget: Budget | None = None) -> str:
    """Render the PDF's pages within a pixel bound, then OCR each page.

    Rendering and every page share one budget.
    """
    budget = budget or Budget(OCR_TIMEOUT)
    pages_dir = work_dir / "ocr-pages"
    pages_dir.mkdir(mode=0o700)
    page_prefix = str(pages_dir / "page")
    _ocr_tool(
        # Grey pages take a third of the space of colour ones in the /tmp
        # tmpfs; tesseract reads them in grey anyway.
        ["pdftoppm", "-gray", "-scale-to", str(OCR_RENDER_LONG_SIDE), "-l", str(OCR_MAX_PAGES), str(pdf_path), page_prefix],
        budget,
        STDERR_MAX_BYTES,
    )
    pages = sorted(pages_dir.glob("page-*.p[gp]m"))
    if not pages:
        pages = sorted(pages_dir.glob("page*.p[gp]m"))
    if not pages:
        raise OcrToolFailed("pdftoppm produced no page images")
    return "\n\n".join(_run_tesseract_image(page, lang, budget) for page in pages)


# ── HTTP ───────────────────────────────────────────────────────────────


# Endpoints a caller without the token may reach. /health answers such a
# caller with its bare readiness only (see health()). Every other route —
# today /validate and /ocr, and any route added later — needs the token
# without having to ask for it, and so does a path that does not exist.
PUBLIC_ENDPOINTS = frozenset({"health"})


@app.before_request
def _require_token():  # noqa: ANN202 - Flask response tuple or None
    """Deny by default: only the public endpoints answer without the token."""
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    return _auth_refusal(request.endpoint or "unknown route")


@app.after_request
def _no_store(response):
    """Answers carry invoice findings and reports: never cache or sniff them."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.errorhandler(RequestEntityTooLarge)
def upload_too_large(_error):
    return jsonify({"error": "upload_too_large", "message": f"upload exceeds the {MAX_UPLOAD_MB} MB limit"}), 413


@app.errorhandler(HTTPException)
def http_error(error: HTTPException):
    """Routing and protocol errors as JSON, like every other answer."""
    return jsonify({"error": (error.name or "error").lower().replace(" ", "_"), "message": error.description or ""}), error.code or 500


@app.errorhandler(Exception)
def internal_error(error: Exception):
    """An unexpected fault: logged here, answered without its detail."""
    if isinstance(error, HTTPException):
        return http_error(error)
    logger.exception("unexpected error while handling %s", request.path)
    return jsonify({"error": "internal_error", "message": "the validator could not process the request"}), 500


class UploadStorageError(Exception):
    """An upload could not be written to the temporary directory."""


def _save_upload(upload: Any, directory: Path, field: str, name: str) -> Path:
    """Store one multipart field under a path of its own.

    The client's filename never becomes the path: two fields whose names end
    up alike after secure_filename(), or that carry none, would otherwise
    overwrite each other and a tool would judge the wrong bytes.
    """
    field_dir = directory / field
    field_dir.mkdir(mode=0o700)
    path = field_dir / name
    try:
        upload.save(str(path))
    except OSError as exc:
        logger.error("could not store the %s upload: %s", field, exc)
        raise UploadStorageError from exc
    return path


def _storage_error():  # noqa: ANN202 - Flask response tuple
    return jsonify({"error": "storage_error", "message": "the upload could not be stored on the validator"}), 507


def _client_name(upload: Any) -> str:
    """The client's filename, sanitised; decides the OCR kind, never logged."""
    return secure_filename(upload.filename or "")[:100] or "-"


def _upload_label(upload: Any) -> str:
    """What the logs say about an upload: its extension, not its name.

    A filename often names the customer or the invoice number.
    """
    suffix = Path(_client_name(upload)).suffix.lower()[:10]
    return suffix or "-"


@app.get("/health")
def health():
    """Readiness for everyone, details for the token holder.

    Without a valid token (or development mode) the answer is the bare
    readiness: enough for the Docker health check and an uptime monitor, but
    no tool versions, auth mode or limits for anyone probing the service.
    Only the token holder's answer hashes the rule files (provenance), so an
    unauthenticated caller cannot keep the worker threads busy with it.
    """
    if not _auth_ok(request):
        ready = _ready()
        return jsonify({"ok": ready}), 200 if ready else 503
    payload = _health_payload()
    ready = bool(payload["ok"] and payload["java"])
    return jsonify(payload), 200 if ready else 503


@app.post("/ocr")
def ocr():
    refusal = _auth_refusal("ocr")
    if refusal is not None:
        return refusal
    if "file" not in request.files:
        return jsonify({"error": "missing_file", "message": "multipart field 'file' is required"}), 400

    kind = (request.form.get("kind") or "auto").lower()
    lang = (request.form.get("lang") or "deu+eng")
    # Restrict to safe tesseract language specifier characters.
    if not re.fullmatch(r"[a-zA-Z0-9+_-]+", lang):
        lang = "deu+eng"
    if kind not in {"image", "pdf", "auto"}:
        return jsonify({"error": "invalid_kind", "message": "kind must be image, pdf or auto"}), 400

    _sweep_stale_temp_now_and_then()
    if not WORK_SLOTS.acquire(blocking=False):
        logger.warning("ocr: concurrency limit reached, rejecting request")
        return jsonify({"error": "ocr_busy", "message": "OCR concurrency limit reached; retry later"}), 503

    try:
        budget = _request_budget(request.form.get("deadline_seconds"), OCR_TIMEOUT)
        upload = request.files["file"]
        client_name = _client_name(upload)
        if kind == "auto":
            kind = "pdf" if client_name.lower().endswith(".pdf") else "image"
        with tempfile.TemporaryDirectory(prefix="ocr-", dir=TEMP_ROOT) as directory:
            temp_dir = Path(directory)
            try:
                temp_file = _save_upload(upload, temp_dir, "file", "document.pdf" if kind == "pdf" else "document.img")
            except UploadStorageError:
                return _storage_error()
            file_size = temp_file.stat().st_size
            if file_size > MAX_UPLOAD_BYTES:
                return jsonify({"error": "upload_too_large", "message": f"upload exceeds the {MAX_UPLOAD_MB} MB limit"}), 413

            logger.info("ocr: kind=%s file=*%s size=%d bytes", kind, _upload_label(upload), file_size)

            try:
                if kind == "pdf":
                    text = _ocr_pdf(temp_file, temp_dir, lang, budget)
                else:
                    _check_image(temp_file)
                    text = _run_tesseract_image(temp_file, lang, budget)
            except (subprocess.TimeoutExpired, BudgetExhausted):
                logger.warning("ocr: time budget of %ds used up", budget.seconds)
                return jsonify({"error": "ocr_timeout", "message": f"OCR did not finish within {budget.seconds}s"}), 504
            except OcrInputError as exc:
                logger.warning("ocr: refused upload: %s", exc.message)
                return jsonify({"error": exc.code, "message": exc.message}), exc.status
            except (OcrToolFailed, RuntimeError) as exc:
                logger.error("ocr: %s", exc)
                return jsonify({"error": "ocr_failed", "message": "the document could not be read by OCR"}), 422
            except OSError as exc:
                logger.error("ocr: OCR tool unavailable: %s", exc)
                return jsonify({"error": "ocr_unavailable", "message": "OCR is not available on this validator"}), 503

            logger.info("ocr: done chars=%d", len(text))
            return jsonify({"text": text}), 200
    finally:
        WORK_SLOTS.release()


@app.post("/validate")
def validate():
    refusal = _auth_refusal("validate")
    if refusal is not None:
        return refusal
    if "file" not in request.files:
        return jsonify({"error": "missing_file", "message": "multipart field 'file' is required"}), 400

    kind = (request.form.get("kind") or "xml").lower()
    scenario = (request.form.get("scenario") or "auto").lower()
    if kind not in {"xml", "pdf"}:
        return jsonify({"error": "invalid_kind", "message": "kind must be xml or pdf"}), 400

    # The budget starts with the request, so time spent storing the upload
    # counts as well.
    budget = _request_budget(request.form.get("deadline_seconds"), JOB_BUDGET)
    _sweep_stale_temp_now_and_then()
    upload = request.files["file"]
    with tempfile.TemporaryDirectory(prefix="request-", dir=TEMP_ROOT) as directory:
        try:
            temp_file = _save_upload(upload, Path(directory), "file", "invoice.pdf" if kind == "pdf" else "invoice.xml")
            xml_temp_file: Path | None = None
            if kind == "pdf" and "xml" in request.files:
                xml_temp_file = _save_upload(request.files["xml"], Path(directory), "xml", "invoice.xml")
        except UploadStorageError:
            return _storage_error()
        file_size = temp_file.stat().st_size
        if file_size > MAX_UPLOAD_BYTES:
            return jsonify({"error": "upload_too_large", "message": f"upload exceeds the {MAX_UPLOAD_MB} MB limit"}), 413

        logger.info("validate: kind=%s scenario=%s file=*%s size=%d bytes budget=%ds", kind, scenario, _upload_label(upload), file_size, budget.seconds)

        # The upload checks run before a validation slot is taken: they are
        # cheap, and their answer must not depend on how busy the service is.
        try:
            verdicts = _upfront_verdicts(kind, temp_file, xml_temp_file)
        except EmbeddedXmlTooLarge:
            logger.warning("validate: refused a PDF whose attached XML unpacks beyond %d bytes", EMBEDDED_XML_MAX_BYTES)
            limit_mb = EMBEDDED_XML_MAX_BYTES // (1024 * 1024)
            return jsonify({"error": "upload_too_large", "message": f"the XML attached to the PDF unpacks beyond {limit_mb} MB"}), 413

        stages = _run_stages(kind, scenario, temp_file, xml_temp_file, verdicts, budget)
        if stages is None:
            logger.warning("validate: concurrency limit reached, rejecting request")
            return jsonify({"error": "validator_busy", "message": "validator concurrency limit reached; retry later"}), 503

    http_status = _response_status(stages)
    summary = {s["id"]: s["status"] for s in stages}
    logger.info("validate: done http=%d results=%s", http_status, summary)
    return jsonify(
        {
            "contract_version": CONTRACT_VERSION,
            "stages": stages,
            "validator_version": "kosit+mustang+verapdf",
            "provenance": _provenance(),
        }
    ), http_status


def _refused_stage(stage_id: str, message: str) -> dict[str, Any]:
    """A check the document fails before its tool runs; a verdict, not a service error."""
    stage = _stage(stage_id, "failed", message, messages=[message])
    if stage_id == "kosit_schematron":
        stage["specification_id"] = ""
        stage["profile_family"] = ""
    elif stage_id == "mustang_zugferd":
        stage["findings"] = []
    return stage


def _upfront_verdicts(kind: str, upload: Path, xml_upload: Path | None) -> dict[str, dict[str, Any]]:
    """Checks the upload decides on its own, keyed by stage id.

    A document with a DOCTYPE is no valid e-invoice, and a kind=pdf upload
    that is no PDF cannot pass the PDF checks. Both fail the checks they would
    have gone through, so a client shows a failed check, not an unreachable
    validator. Raises EmbeddedXmlTooLarge for an oversized attachment.
    """
    verdicts: dict[str, dict[str, Any]] = {}
    if kind == "xml":
        if _declares_doctype(upload):
            logger.warning("validate: refused an XML upload with a DOCTYPE declaration")
            verdicts["kosit_schematron"] = _refused_stage("kosit_schematron", DOCTYPE_REFUSED)
            verdicts["mustang_zugferd"] = _refused_stage("mustang_zugferd", DOCTYPE_REFUSED)
        return verdicts

    if xml_upload is not None and _declares_doctype(xml_upload):
        logger.warning("validate: refused an accompanying XML with a DOCTYPE declaration")
        verdicts["kosit_schematron"] = _refused_stage("kosit_schematron", DOCTYPE_REFUSED)
    if not _looks_like_pdf(upload):
        logger.warning("validate: kind=pdf upload is not a PDF")
        verdicts["mustang_zugferd"] = _refused_stage("mustang_zugferd", NOT_A_PDF)
        verdicts["pdfa3b"] = _refused_stage("pdfa3b", NOT_A_PDF)
        return verdicts
    # Every attached XML counts: a harmless first attachment must not cover
    # a later one with a DOCTYPE.
    if any(_declares_doctype(embedded) for embedded in _embedded_xmls(upload)):
        logger.warning("validate: refused a PDF whose embedded XML has a DOCTYPE declaration")
        verdicts["mustang_zugferd"] = _refused_stage("mustang_zugferd", DOCTYPE_REFUSED)
    # Every other stream counts as well, whatever it says it is: the tools
    # follow the references of the PDF, not the stream's own label.
    for stage_id, message in _pdf_scan_verdicts(upload).items():
        if stage_id not in verdicts:
            logger.warning("validate: refused a PDF for %s: %s", stage_id, message)
            verdicts[stage_id] = _refused_stage(stage_id, message)
    # The accompanying XML refused above must not reach Mustang either.
    if (
        "kosit_schematron" in verdicts
        and "mustang_zugferd" not in verdicts
        and _mustang_input(kind, upload, xml_upload) == xml_upload
    ):
        verdicts["mustang_zugferd"] = _refused_stage("mustang_zugferd", DOCTYPE_REFUSED)
    return verdicts


def _run_stages(
    kind: str,
    scenario: str,
    upload: Path,
    xml_upload: Path | None,
    verdicts: dict[str, dict[str, Any]],
    budget: Budget | None = None,
) -> list[dict[str, Any]] | None:
    """Run the tools the request still needs; None when no validation slot is free.

    The tools run one after the other on one budget; each gets what the ones
    before it left.
    """
    budget = budget or Budget(JOB_BUDGET)
    runs_kosit = "kosit_schematron" not in verdicts and (kind == "xml" or xml_upload is not None)
    runs_tool = runs_kosit or "mustang_zugferd" not in verdicts or (kind == "pdf" and "pdfa3b" not in verdicts)
    if runs_tool and not WORK_SLOTS.acquire(blocking=False):
        return None

    try:
        stages: list[dict[str, Any]] = []
        separate_xml: Path | None = None
        if "kosit_schematron" in verdicts:
            stages.append(verdicts["kosit_schematron"])
        elif kind == "xml":
            stages.append(_run_kosit(upload, scenario, budget))
        elif xml_upload is not None:
            # PDF with an accompanying extracted XML (sent by the PHP client).
            # Run KoSIT on the XML, veraPDF on the PDF, Mustang on the PDF
            # when it carries the invoice, else on the XML.
            separate_xml = xml_upload
            logger.info("validate: running KoSIT on provided XML (%d bytes)", xml_upload.stat().st_size)
            stages.append(_run_kosit(xml_upload, scenario, budget))
        else:
            stages.append(_stage("kosit_schematron", "skipped", "KoSIT validates XML; send extracted XML alongside the PDF to enable KoSIT validation"))

        if "mustang_zugferd" in verdicts:
            stages.append(verdicts["mustang_zugferd"])
        else:
            mustang_stage = _run_mustang(_mustang_input(kind, upload, xml_upload), budget)
            if separate_xml is not None:
                # Advisory cross-check: KoSIT judged the separate XML, Mustang the
                # PDF. If the two carry different content, both verdicts are about
                # to describe different documents.
                mustang_stage["embedded_xml_matches"] = _embedded_xml_matches(upload, separate_xml)
            stages.append(mustang_stage)

        if kind == "pdf":
            stages.append(verdicts["pdfa3b"] if "pdfa3b" in verdicts else _run_verapdf(upload, budget))
        return stages
    finally:
        if runs_tool:
            WORK_SLOTS.release()
