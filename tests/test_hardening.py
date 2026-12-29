"""Input checks and report handling of the validator service.

- XML with a DOCTYPE (entity expansion, external entities) never reaches the
  Java tools; e-invoice syntaxes use no DTD. The document fails the checks it
  would have gone through, so a client shows a failed check instead of an
  unreachable validator. A DOCTYPE behind a long comment is found as well.
- kind=pdf only hands PDF files to Mustang and veraPDF.
- These upload checks answer even while every validation slot is taken.
- The XML attached to a PDF is unpacked within a size limit, the stream walk
  is linear, and the XMP packet is not taken for the invoice.
- A non-ASCII Authorization header is a 401, not a 500.
- The KoSIT verdict comes from the report (rep:assessment), its warnings are
  kept apart from its errors.
- Answers are never cached; the OCR endpoint renders a bounded number of pages.
"""

from __future__ import annotations

import importlib.util
import base64
import io
import itertools
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "app.py"
SPEC = importlib.util.spec_from_file_location("validator_app_hardening", MODULE_PATH)
assert SPEC and SPEC.loader
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)

FIXTURES = Path(__file__).parent / "fixtures" / "kosit"

DOCTYPE_XML = (
    b'<?xml version="1.0"?>\n'
    b'<!DOCTYPE Invoice [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>\n'
    b"<Invoice><Note>&lol2;</Note></Invoice>"
)


class ValidatorHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        validator.TEMP_ROOT = self.root
        validator.KOSIT_JAR = self.root / "validationtool.jar"
        validator.SCENARIOS_XR = self.root / "scenarios/xrechnung/scenarios.xml"
        validator.SCENARIOS_PEPPOL = self.root / "scenarios/peppol-bis/scenarios.xml"
        self.verapdf_bin = validator.VERAPDF_BIN
        validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True
        validator.WORK_SLOTS = validator.threading.BoundedSemaphore(1)
        self.embedded_limit = getattr(validator, "EMBEDDED_XML_MAX_BYTES", None)
        self.client = validator.app.test_client()

    def tearDown(self) -> None:
        if self.embedded_limit is not None:
            validator.EMBEDDED_XML_MAX_BYTES = self.embedded_limit
        validator.VERAPDF_BIN = self.verapdf_bin
        self.temp_dir.cleanup()

    def _post(self, data: dict, headers: dict | None = None):  # noqa: ANN202 - Flask test response
        return self.client.post("/validate", data=data, content_type="multipart/form-data", headers=headers or {})

    @staticmethod
    def _stages(response) -> dict:  # noqa: ANN001 - Flask test response
        return {stage["id"]: stage for stage in response.json["stages"]}

    @staticmethod
    def _pdf_with_attachment(xml: bytes) -> bytes:
        """Minimal PDF-shaped file carrying one deflated EmbeddedFile stream."""
        return (
            b"%PDF-1.7\n5 0 obj\n<< /Type /EmbeddedFile /Subtype /text#2Fxml /Filter /FlateDecode >>\nstream\n"
            + zlib.compress(xml)
            + b"\nendstream\nendobj\n%%EOF\n"
        )

    def test_xml_with_a_doctype_fails_without_running_a_tool(self) -> None:
        with patch.object(validator, "_run_kosit") as kosit, patch.object(validator, "_run_mustang") as mustang:
            response = self._post({"file": (io.BytesIO(DOCTYPE_XML), "invoice.xml"), "kind": "xml"})

        self.assertEqual(200, response.status_code)
        stages = self._stages(response)
        self.assertEqual({"kosit_schematron": "failed", "mustang_zugferd": "failed"}, {k: v["status"] for k, v in stages.items()})
        self.assertIn("DOCTYPE", stages["kosit_schematron"]["messages"][0])
        self.assertIn("DOCTYPE", stages["mustang_zugferd"]["messages"][0])
        self.assertNotIn("infrastructure_error", stages["kosit_schematron"])
        kosit.assert_not_called()
        mustang.assert_not_called()

    def test_a_doctype_behind_a_long_comment_is_found(self) -> None:
        padded = DOCTYPE_XML.replace(b"?>\n", b"?>\n<!--" + b"x" * (validator.PROLOG_SCAN_BYTES * 2) + b"-->\n", 1)
        with patch.object(validator, "_run_kosit") as kosit, patch.object(validator, "_run_mustang") as mustang:
            response = self._post({"file": (io.BytesIO(padded), "invoice.xml"), "kind": "xml"})

        self.assertEqual("failed", self._stages(response)["kosit_schematron"]["status"])
        kosit.assert_not_called()
        mustang.assert_not_called()

    def test_utf16_xml_with_a_doctype_is_refused(self) -> None:
        payload = DOCTYPE_XML.decode("ascii").replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode("utf-16")
        with patch.object(validator, "_run_kosit") as kosit:
            response = self._post({"file": (io.BytesIO(payload), "invoice.xml"), "kind": "xml"})

        self.assertEqual("failed", self._stages(response)["kosit_schematron"]["status"])
        kosit.assert_not_called()

    def test_accompanying_xml_with_a_doctype_fails_kosit_only(self) -> None:
        with patch.object(validator, "_run_kosit") as kosit, patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ) as mustang, patch.object(validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")):
            response = self._post(
                {
                    "file": (io.BytesIO(self._pdf_with_attachment(b"<Invoice/>")), "invoice.pdf"),
                    "xml": (io.BytesIO(DOCTYPE_XML), "invoice.xml"),
                    "kind": "pdf",
                }
            )

        stages = self._stages(response)
        self.assertEqual("failed", stages["kosit_schematron"]["status"])
        self.assertEqual("passed", stages["mustang_zugferd"]["status"])
        kosit.assert_not_called()
        mustang.assert_called_once()

    def test_pdf_whose_embedded_xml_has_a_doctype_fails_mustang_only(self) -> None:
        pdf = self._pdf_with_attachment(DOCTYPE_XML)
        with patch.object(validator, "_run_mustang") as mustang, patch.object(
            validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")
        ) as verapdf:
            response = self._post({"file": (io.BytesIO(pdf), "invoice.pdf"), "kind": "pdf"})

        stages = self._stages(response)
        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        self.assertEqual("passed", stages["pdfa3b"]["status"])
        mustang.assert_not_called()
        verapdf.assert_called_once()

    def test_pdf_kind_fails_the_pdf_checks_for_a_file_that_is_no_pdf(self) -> None:
        with patch.object(validator, "_run_mustang") as mustang, patch.object(validator, "_run_verapdf") as verapdf:
            response = self._post({"file": (io.BytesIO(b"<Invoice/>"), "invoice.pdf"), "kind": "pdf"})

        self.assertEqual(200, response.status_code)
        stages = self._stages(response)
        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        self.assertEqual("failed", stages["pdfa3b"]["status"])
        self.assertIn("not a PDF", stages["pdfa3b"]["messages"][0])
        mustang.assert_not_called()
        verapdf.assert_not_called()

    def test_upload_checks_answer_while_every_slot_is_taken(self) -> None:
        self.assertTrue(validator.WORK_SLOTS.acquire(blocking=False))
        try:
            refused = self._post({"file": (io.BytesIO(DOCTYPE_XML), "invoice.xml"), "kind": "xml"})
            busy = self._post({"file": (io.BytesIO(b'<?xml version="1.0"?><Invoice/>'), "invoice.xml"), "kind": "xml"})
        finally:
            validator.WORK_SLOTS.release()

        self.assertEqual(200, refused.status_code)
        self.assertEqual("failed", self._stages(refused)["kosit_schematron"]["status"])
        self.assertEqual(503, busy.status_code)

    def test_an_attachment_that_unpacks_beyond_the_limit_is_refused(self) -> None:
        validator.EMBEDDED_XML_MAX_BYTES = 64 * 1024
        pdf = self._pdf_with_attachment(b'<?xml version="1.0"?><Invoice>' + b" " * (4 * 1024 * 1024) + b"</Invoice>")
        with patch.object(validator, "_run_mustang") as mustang:
            response = self._post({"file": (io.BytesIO(pdf), "invoice.pdf"), "kind": "pdf"})

        self.assertEqual(413, response.status_code)
        self.assertEqual("upload_too_large", response.json["error"])
        mustang.assert_not_called()

    def test_inflating_stops_at_the_limit(self) -> None:
        with self.assertRaises(validator.EmbeddedXmlTooLarge):
            validator._inflate(zlib.compress(b"<" + b"a" * (32 * 1024 * 1024)), 1024)
        self.assertEqual(b"<Invoice/>", validator._inflate(zlib.compress(b"<Invoice/>"), 1024))
        self.assertIsNone(validator._inflate(zlib.compress(b"<Invoice/>")[:-6], 1024), "A cut-off stream is unreadable.")

    def test_the_xmp_packet_is_not_taken_for_the_attachment(self) -> None:
        xmp = (
            b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>\n<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:Description xmlns:fx="urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#"/></x:xmpmeta>'
        )
        invoice = b'<?xml version="1.0"?><rsm:CrossIndustryInvoice/>'
        pdf_path = self.root / "hybrid.pdf"
        pdf_path.write_bytes(
            b"%PDF-1.7\n4 0 obj\n<< /Type /Metadata /Subtype /XML >>\nstream\n"
            + xmp
            + b"\nendstream\nendobj\n"
            + self._pdf_with_attachment(invoice)[len(b"%PDF-1.7\n"):]
        )

        self.assertEqual(invoice, validator._embedded_xml_bytes(pdf_path))

    def test_the_stream_walk_is_linear(self) -> None:
        pdf_path = self.root / "streams.pdf"
        pdf_path.write_bytes(b"%PDF-1.7\n" + b"/Subtype /XML stream\n" * 100_000)

        started = time.monotonic()
        self.assertIsNone(validator._embedded_xml_bytes(pdf_path))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_plain_xml_still_validates(self) -> None:
        with patch.object(validator, "_run_kosit", return_value=validator._stage("kosit_schematron", "passed")), patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ):
            response = self._post({"file": (io.BytesIO(b'<?xml version="1.0"?><Invoice/>'), "invoice.xml"), "kind": "xml"})

        self.assertEqual(200, response.status_code)

    def test_non_ascii_authorization_header_is_unauthorized_not_an_error(self) -> None:
        validator.TOKEN = "secret-token"
        try:
            response = self.client.post(
                "/validate",
                data={"file": (io.BytesIO(b"<Invoice/>"), "invoice.xml")},
                content_type="multipart/form-data",
                headers={"Authorization": "Bearer sécret"},
            )
        finally:
            validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True

        self.assertEqual(401, response.status_code)

    def test_answers_are_not_cached(self) -> None:
        response = self.client.get("/health")

        self.assertEqual("no-store", response.headers.get("Cache-Control"))
        self.assertEqual("nosniff", response.headers.get("X-Content-Type-Options"))

    def test_kosit_verdict_comes_from_the_report(self) -> None:
        from lxml import etree

        accepted = etree.parse(str(FIXTURES / "kosit-1.6.2-accepted-report.xml"))
        rejected = etree.parse(str(FIXTURES / "kosit-1.6.2-rejected-report.xml"))

        self.assertTrue(validator._kosit_report_verdict(accepted))
        self.assertFalse(validator._kosit_report_verdict(rejected))
        self.assertIsNone(validator._kosit_report_verdict(etree.fromstring(b"<report/>").getroottree()))

    def test_kosit_stage_reads_errors_and_verdict_from_a_real_report(self) -> None:
        validator.KOSIT_JAR.write_bytes(b"jar")
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice/>")

        def fake_run(cmd, *args, **kwargs):  # noqa: ANN001, ANN003, ANN202 - subprocess double
            out_dir = Path(cmd[cmd.index("-o") + 1])
            shutil.copy(FIXTURES / "kosit-1.6.2-rejected-report.xml", out_dir / "invoice-report.xml")
            return subprocess.CompletedProcess(cmd, 1, b"Acceptable:  0  Rejected:  1", b"")

        with patch.object(validator, "_run_tool", side_effect=fake_run):
            stage = validator._run_kosit_stage(invoice, "xrechnung", "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0")

        self.assertEqual("failed", stage["status"])
        self.assertEqual(1, len(stage["messages"]))
        self.assertIn("BR-DE-15", stage["messages"][0])
        self.assertEqual([], stage["warnings"])
        self.assertNotIn("infrastructure_error", stage)

    def test_an_accepting_report_wins_over_a_non_zero_exit(self) -> None:
        validator.KOSIT_JAR.write_bytes(b"jar")
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice/>")

        def fake_run(cmd, *args, **kwargs):  # noqa: ANN001, ANN003, ANN202 - subprocess double
            out_dir = Path(cmd[cmd.index("-o") + 1])
            shutil.copy(FIXTURES / "kosit-1.6.2-accepted-report.xml", out_dir / "invoice-report.xml")
            return subprocess.CompletedProcess(cmd, 2, b"", b"")

        with patch.object(validator, "_run_tool", side_effect=fake_run):
            stage = validator._run_kosit_stage(invoice, "xrechnung", "urn:cen.eu:en16931:2017")

        self.assertEqual("passed", stage["status"])

    def test_verapdf_report_of_an_unreadable_pdf_fails_with_its_reason(self) -> None:
        stage = self._verapdf_stage("verapdf-1.28-unreadable-report.xml")

        self.assertEqual("failed", stage["status"])
        self.assertNotIn("infrastructure_error", stage)
        self.assertIn("startxref", stage["messages"][0])

    def test_verapdf_run_without_a_result_is_no_verdict(self) -> None:
        stage = self._verapdf_stage("verapdf-out-of-memory-report.xml")

        self.assertEqual("validator_process", stage.get("infrastructure_error"))
        self.assertIn("OutOfMemoryError", stage["reason"])

    def _verapdf_stage(self, fixture: str) -> dict:
        validator.VERAPDF_BIN = self.root / "verapdf"
        validator.VERAPDF_BIN.write_bytes(b"#!/bin/sh\n")
        pdf = self.root / "invoice.pdf"
        pdf.write_bytes(b"%PDF-1.7\n%%EOF\n")
        report = (Path(__file__).parent / "fixtures" / "verapdf" / fixture).read_bytes()

        with patch.object(validator, "_run_tool", return_value=subprocess.CompletedProcess([], 1, report, b"")):
            return validator._run_verapdf(pdf)

    def test_verapdf_report_is_cut_from_surrounding_output(self) -> None:
        report = b'<?xml version="1.0"?><report><validationReport isCompliant="true"/></report>'

        self.assertEqual(report, validator._verapdf_report_payload(b"Picked up JAVA_TOOL_OPTIONS\n" + report + b"\nWARNING: late log line\n"))

    def test_ocr_renders_a_bounded_number_of_pages(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):  # noqa: ANN001, ANN003, ANN202 - subprocess double
            calls.append(cmd)
            prefix = Path(cmd[-1])
            (prefix.parent / "page-1.ppm").write_bytes(b"P6")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch.object(validator, "_run_tool", side_effect=fake_run), patch.object(validator, "_run_tesseract_image", return_value="text"):
            work_dir = self.root / "ocr"
            work_dir.mkdir()
            validator._ocr_pdf(self.root / "scan.pdf", work_dir, "deu")

        self.assertIn("-l", calls[0])
        self.assertEqual(str(validator.OCR_MAX_PAGES), calls[0][calls[0].index("-l") + 1])



class UploadAmplificationTest(unittest.TestCase):
    """Bounded work per upload, whatever a PDF or XML is built like."""

    setUp = ValidatorHardeningTest.setUp
    tearDown = ValidatorHardeningTest.tearDown
    _post = ValidatorHardeningTest._post
    _stages = staticmethod(ValidatorHardeningTest._stages)

    @staticmethod
    def _stream(body: bytes) -> bytes:
        return b"<< /Type /EmbeddedFile /Subtype /text#2Fxml /Filter /FlateDecode >>\nstream\n" + body + b"\nendstream\n"

    def test_many_cut_off_attachments_share_one_unpack_budget(self) -> None:
        validator.EMBEDDED_XML_MAX_BYTES = 256 * 1024
        # Incompressible text, so a cut stream still unpacks to almost all of it.
        cut = zlib.compress(b'<?xml version="1.0"?><Invoice>' + os.urandom(50 * 1024).hex().encode())[:-200]
        pdf_path = self.root / "many.pdf"
        pdf_path.write_bytes(b"%PDF-1.7\n" + self._stream(cut) * 40)

        with self.assertRaises(validator.EmbeddedXmlTooLarge):
            list(validator._embedded_xmls(pdf_path))

    def test_only_a_bounded_number_of_streams_is_looked_into(self) -> None:
        cut = zlib.compress(b'<?xml version="1.0"?><Invoice>' + b" " * 1024)[:-20]
        pdf_path = self.root / "many.pdf"
        pdf_path.write_bytes(b"%PDF-1.7\n" + self._stream(cut) * 200)

        with patch.object(validator, "_inflate_counted", wraps=validator._inflate_counted) as inflate:
            self.assertEqual([], list(validator._embedded_xmls(pdf_path)))
        self.assertEqual(validator.EMBEDDED_XML_MAX_CANDIDATES, inflate.call_count)

    def test_a_doctype_in_a_later_attachment_is_found(self) -> None:
        pdf = (
            b"%PDF-1.7\n"
            + self._stream(zlib.compress(b'<?xml version="1.0"?><Invoice/>'))
            + self._stream(zlib.compress(DOCTYPE_XML))
        )
        with patch.object(validator, "_run_mustang") as mustang, patch.object(
            validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")
        ):
            response = self._post({"file": (io.BytesIO(pdf), "invoice.pdf"), "kind": "pdf"})

        self.assertEqual("failed", self._stages(response)["mustang_zugferd"]["status"])
        mustang.assert_not_called()

    def test_a_doctype_in_utf32_is_found(self) -> None:
        self.assertTrue(validator._declares_doctype(DOCTYPE_XML.decode("ascii").encode("utf-32")))

    def test_the_fingerprint_ignores_layout_but_not_content(self) -> None:
        compact = b'<?xml version="1.0"?><a xmlns="urn:x" k="1" j="2"><b>x</b><c/></a>'
        indented = b'<?xml version="1.0"?>\r\n<p:a xmlns:p="urn:x" j="2" k="1">\n  <!-- c -->\n  <p:b> x </p:b>\n  <p:c></p:c>\n</p:a>\n'
        self.assertEqual(validator._xml_fingerprint(compact), validator._xml_fingerprint(indented))
        for other in (
            b'<a xmlns="urn:x" k="1" j="2"><b>y</b><c/></a>',
            b'<a xmlns="urn:x" k="1" j="3"><b>x</b><c/></a>',
            b'<a xmlns="urn:y" k="1" j="2"><b>x</b><c/></a>',
            b'<a xmlns="urn:x" k="1" j="2"><b/>x<c/></a>',
            b'<a xmlns="urn:x" k="1" j="2"><b>x<c/></b></a>',
        ):
            with self.subTest(other=other):
                self.assertNotEqual(validator._xml_fingerprint(compact), validator._xml_fingerprint(other))

    def test_the_fingerprint_reads_a_large_document_as_a_stream(self) -> None:
        document = b"<a>" + b"<b>1</b>" * 300_000 + b"</a>"
        with patch.object(validator.etree, "fromstring", side_effect=AssertionError("no full tree")):
            self.assertRegex(validator._xml_fingerprint(document), r"^[0-9a-f]{64}$")


class DoctypePrefilterTest(unittest.TestCase):
    """The DOCTYPE check refuses what it cannot read, and reads every PDF stream.

    The tools parse the XML of an upload, the XML attached to a PDF and its
    XMP metadata with their own parsers. A document the check cannot read up
    to the root element, a stream it cannot decode, and a DOCTYPE in any
    stream (whatever the stream declares itself to be) never reach them.
    """

    setUp = ValidatorHardeningTest.setUp
    tearDown = ValidatorHardeningTest.tearDown
    _post = ValidatorHardeningTest._post
    _stages = staticmethod(ValidatorHardeningTest._stages)

    PADDED_DOCTYPE = b"<!DOCTYPE a [" + b" " * 600 + b'<!ENTITY x SYSTEM "file:///proc/self/environ">]><a>&x;</a>'

    def _post_pdf(self, pdf: bytes):  # noqa: ANN202 - Flask test response and mocks
        with patch.object(validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")) as mustang, patch.object(
            validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")
        ) as verapdf:
            response = self._post({"file": (io.BytesIO(pdf), "invoice.pdf"), "kind": "pdf"})
        return self._stages(response), mustang, verapdf

    @staticmethod
    def _pdf(*streams: tuple[bytes, bytes]) -> bytes:
        body = b"%PDF-1.7\n"
        for number, (dictionary, data) in enumerate(streams, start=1):
            body += b"%d 0 obj\n" % number + dictionary + b"\nstream\n" + data + b"\nendstream\nendobj\n"
        return body + b"%%EOF\n"

    def test_an_xml_upload_in_an_unknown_encoding_is_refused(self) -> None:
        payload = b'<?xml version="1.0" encoding="x-unknown-7"?>\n<Invoice/>'
        with patch.object(validator, "_run_kosit") as kosit, patch.object(validator, "_run_mustang") as mustang:
            response = self._post({"file": (io.BytesIO(payload), "invoice.xml"), "kind": "xml"})

        stages = self._stages(response)
        self.assertEqual("failed", stages["kosit_schematron"]["status"])
        kosit.assert_not_called()
        mustang.assert_not_called()

    def test_an_unreadable_prolog_is_refused(self) -> None:
        self.assertTrue(validator._declares_doctype(b'<?xml version="1.0" encoding="x-unknown-7"?><Invoice/>'))
        self.assertTrue(validator._declares_doctype(b'<?xml version="1.0" encoding="UTF-7"?>+ADw-!DOCTYPE a+AD4-<a/>'))
        self.assertTrue(validator._declares_doctype(b"<?xml version=\"1.0\"?>\xff\xfe<"))
        self.assertFalse(validator._declares_doctype(b'<?xml version="1.0"?><Invoice/>'))
        self.assertFalse(validator._declares_doctype(b""), "An empty document declares nothing.")

    def test_an_unreadable_file_is_refused(self) -> None:
        self.assertTrue(validator._declares_doctype(self.root / "missing.xml"))

    def test_an_attachment_without_xml_declaration_and_a_padded_doctype_is_refused(self) -> None:
        pdf = self._pdf((b"<< /Type /EmbeddedFile /Filter /FlateDecode >>", zlib.compress(self.PADDED_DOCTYPE)))
        stages, mustang, _ = self._post_pdf(pdf)

        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        mustang.assert_not_called()

    def test_a_stream_that_does_not_call_itself_an_attachment_is_read_as_well(self) -> None:
        pdf = self._pdf((b"<< /Length 99 /Filter /FlateDecode >>", zlib.compress(self.PADDED_DOCTYPE)))
        stages, mustang, verapdf = self._post_pdf(pdf)

        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        self.assertEqual("failed", stages["pdfa3b"]["status"])
        mustang.assert_not_called()
        verapdf.assert_not_called()

    def test_doctypes_in_other_encodings_and_filters_are_found(self) -> None:
        doctype = b'<?xml version="1.0"?>' + self.PADDED_DOCTYPE
        cases = {
            "utf-16 without declaration": (b"<< >>", self.PADDED_DOCTYPE.decode("ascii").encode("utf-16")),
            "utf-32 deflated": (b"<< /Filter /FlateDecode >>", zlib.compress(self.PADDED_DOCTYPE.decode("ascii").encode("utf-32-be"))),
            "ebcdic": (b"<< >>", self.PADDED_DOCTYPE.decode("ascii").encode("cp037")),
            "ascii hex": (b"<< /Filter /ASCIIHexDecode >>", doctype.hex().encode() + b">"),
            "ascii85 and flate": (b"<< /Filter [/ASCII85Decode /FlateDecode] >>", base64.a85encode(zlib.compress(doctype)) + b"~>"),
            "run length": (
                b"<< /Filter /RunLengthDecode >>",
                b"".join(bytes([len(doctype[i:i + 128]) - 1]) + doctype[i:i + 128] for i in range(0, len(doctype), 128)) + b"\x80",
            ),
            "png predictor": (
                b"<< /Filter /FlateDecode /DecodeParms << /Predictor 12 /Columns 8 >> >>",
                zlib.compress(self._png_up_rows(doctype, 8)),
            ),
        }
        for label, stream in cases.items():
            with self.subTest(label):
                stages, mustang, _ = self._post_pdf(self._pdf(stream))
                self.assertEqual("failed", stages["mustang_zugferd"]["status"], label)
                mustang.assert_not_called()

    def test_streams_the_scan_cannot_read_are_refused(self) -> None:
        cases = {
            "lzw": self._pdf((b"<< /Filter /LZWDecode >>", b"\x80\x0b\x60\x50")),
            "indirect filter": self._pdf((b"<< /Filter 7 0 R >>", b"x")),
            "encrypted": self._pdf((b"<< /Filter /FlateDecode >>", zlib.compress(b"q Q"))) + b"trailer << /Encrypt 9 0 R >>\n",
            "cut at a stray endstream": self._pdf((b"<< /Filter /FlateDecode >>", zlib.compress(b"x" * 10)[:-4])),
        }
        for label, pdf in cases.items():
            with self.subTest(label):
                stages, mustang, verapdf = self._post_pdf(pdf)
                self.assertEqual("failed", stages["mustang_zugferd"]["status"], label)
                self.assertEqual("failed", stages["pdfa3b"]["status"], label)
                self.assertIn("could not be checked", stages["pdfa3b"]["messages"][0])
                mustang.assert_not_called()
                verapdf.assert_not_called()

    def test_compressed_data_ending_in_a_line_break_is_read_whole(self) -> None:
        invoice = b'<?xml version="1.0" encoding="UTF-8"?><rsm:CrossIndustryInvoice xmlns:rsm="urn:x"/>'
        for last in (b"\n", b"\r"):
            with self.subTest(repr(last)):
                # The last byte of a zlib stream is the low byte of the byte sum in its Adler-32 checksum:
                # five letters in a comment span more than 256 sums, so one of them ends in the line break.
                packed = next(
                    packed
                    for packed in (zlib.compress(invoice + b"<!-- " + bytes(letters) + b" -->") for letters in itertools.product(range(0x41, 0x7B), repeat=5))
                    if packed.endswith(last)
                )
                for dictionary in (b"<< /Type /EmbeddedFile /Filter /FlateDecode >>", b"<< /Type /EmbeddedFile /Filter /FlateDecode /Length %d >>" % len(packed)):
                    pdf = self._pdf((dictionary, packed))
                    stages, mustang, verapdf = self._post_pdf(pdf)
                    self.assertEqual("passed", stages["mustang_zugferd"]["status"], dictionary)
                    self.assertEqual("passed", stages["pdfa3b"]["status"], dictionary)
                    mustang.assert_called_once()
                    verapdf.assert_called_once()
                    path = self.root / "line-break.pdf"
                    path.write_bytes(pdf)
                    self.assertTrue(validator._embedded_xml_bytes(path).startswith(invoice), dictionary)

    def test_a_pdf_beyond_the_scan_limit_is_refused(self) -> None:
        limit = validator.PDF_SCAN_MAX_BYTES
        validator.PDF_SCAN_MAX_BYTES = 1024 * 1024
        try:
            stages, mustang, _ = self._post_pdf(self._pdf((b"<< /Filter /FlateDecode >>", zlib.compress(b" " * (4 * 1024 * 1024)))))
        finally:
            validator.PDF_SCAN_MAX_BYTES = limit

        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        mustang.assert_not_called()

    def test_a_regular_hybrid_pdf_reaches_the_tools(self) -> None:
        xmp = b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/"/><?xpacket end="w"?>'
        invoice = b'<?xml version="1.0" encoding="UTF-8"?><rsm:CrossIndustryInvoice xmlns:rsm="urn:x"/>'
        pdf = self._pdf(
            (b"<< /Type /Metadata /Subtype /XML /Length 120 >>", xmp),
            (b"<< /Filter /FlateDecode /Length 40 >>", zlib.compress(b"BT /F1 12 Tf (Rechnung) Tj ET")),
            (b"<< /Type /XObject /Subtype /Image /Filter /DCTDecode >>", b"\xff\xd8\xff\xe0" + os.urandom(2048)),
            (b"<< /Type /XRef /Filter /FlateDecode /DecodeParms << /Columns 5 /Predictor 12 >> >>", zlib.compress(self._png_up_rows(b"\x01\x00\x0a\x00\x00" * 4, 5))),
            (b"<< /Type /EmbeddedFile /Subtype /text#2Fxml /Filter /FlateDecode >>", zlib.compress(invoice)),
        )
        stages, mustang, verapdf = self._post_pdf(pdf)

        self.assertEqual("passed", stages["mustang_zugferd"]["status"])
        self.assertEqual("passed", stages["pdfa3b"]["status"])
        mustang.assert_called_once()
        verapdf.assert_called_once()

    @staticmethod
    def _png_up_rows(data: bytes, columns: int) -> bytes:
        """PNG "Up" predictor rows of the data, as a PDF writer stores them."""
        data = data.ljust(-(-len(data) // columns) * columns, b" ")
        out = b""
        previous = bytes(columns)
        for start in range(0, len(data), columns):
            row = data[start:start + columns]
            out += b"\x02" + bytes((value - above) & 0xFF for value, above in zip(row, previous))
            previous = row
        return out


class HealthAndDevelopmentModeTest(unittest.TestCase):
    """/health does its work for the token holder only; development mode serves no browser."""

    setUp = ValidatorHardeningTest.setUp
    tearDown = ValidatorHardeningTest.tearDown

    def test_the_bare_readiness_computes_no_provenance(self) -> None:
        validator.TOKEN = "secret-token"
        try:
            with patch.object(validator, "_provenance", side_effect=AssertionError("provenance computed")) as provenance:
                response = self.client.get("/health")
            self.assertEqual(["ok"], sorted(response.json.keys()))
            provenance.assert_not_called()

            with patch.object(validator, "_provenance", return_value={"fingerprint": "x"}) as provenance:
                response = self.client.get("/health", headers={"Authorization": "Bearer secret-token"})
            self.assertIn("provenance", response.json)
            provenance.assert_called_once()
        finally:
            validator.TOKEN = ""

    def test_development_mode_refuses_a_request_a_browser_sends(self) -> None:
        for headers in ({"Origin": "https://example.test"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Mode": "no-cors"}):
            with self.subTest(headers=headers), patch.object(validator, "_run_kosit") as kosit:
                response = self.client.post(
                    "/validate",
                    data={"file": (io.BytesIO(b'<?xml version="1.0"?><Invoice/>'), "invoice.xml"), "kind": "xml"},
                    content_type="multipart/form-data",
                    headers=headers,
                )
                self.assertEqual(401, response.status_code)
                kosit.assert_not_called()
                self.assertEqual(["ok"], sorted(self.client.get("/health", headers=headers).json.keys()))

    def test_development_mode_serves_a_server_side_client(self) -> None:
        with patch.object(validator, "_run_kosit", return_value=validator._stage("kosit_schematron", "passed")), patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ):
            response = self._post({"file": (io.BytesIO(b'<?xml version="1.0"?><Invoice/>'), "invoice.xml"), "kind": "xml"})
        self.assertEqual(200, response.status_code)

    _post = ValidatorHardeningTest._post


class LoggingTest(unittest.TestCase):
    """Logs carry no invoice content or customer names by default."""

    def test_the_default_log_level_leaves_tool_output_out(self) -> None:
        self.assertEqual(validator.logging.INFO, validator.logger.level)

    def test_an_upload_is_logged_by_its_extension_only(self) -> None:
        class Upload:
            filename = "Rechnung_Mustermann_GmbH_2026-0042.pdf"

        self.assertEqual(".pdf", validator._upload_label(Upload()))

    def test_ocr_pages_are_rendered_in_grey(self) -> None:
        calls: list[list[str]] = []

        def fake_run_tool(cmd, timeout, **kwargs):  # noqa: ANN001, ANN003, ANN202
            calls.append(cmd)
            if cmd[0] == "pdftoppm":
                (Path(cmd[-1]).parent / "page-1.pgm").write_bytes(b"P5")
            return subprocess.CompletedProcess(cmd, 0, b"text", b"")

        with tempfile.TemporaryDirectory() as work, patch.object(validator, "_run_tool", side_effect=fake_run_tool):
            self.assertEqual("text", validator._ocr_pdf(Path(work) / "scan.pdf", Path(work), "deu"))
        self.assertIn("-gray", calls[0])
        self.assertEqual("tesseract", calls[1][0])

if __name__ == "__main__":
    unittest.main()
