from __future__ import annotations

import base64
import importlib.util
import io
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "app.py"
SPEC = importlib.util.spec_from_file_location("validator_app", MODULE_PATH)
assert SPEC and SPEC.loader
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00\x00")) + chunk(b"IEND", b"")


# A readable image upload; OCR refuses files it cannot size.
TINY_PNG = _png(1, 1)


class ValidatorAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        validator.TEMP_ROOT = self.root
        validator.KOSIT_JAR = self.root / "validationtool.jar"
        validator.MUSTANG_JAR = self.root / "mustang-cli.jar"
        validator.VERAPDF_BIN = self.root / "verapdf-installed/bin/verapdf"
        validator.SCENARIOS_XR = self.root / "scenarios/xrechnung/scenarios.xml"
        validator.SCENARIOS_PEPPOL = self.root / "scenarios/peppol-bis/scenarios.xml"
        validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True
        validator.WORK_SLOTS = validator.threading.BoundedSemaphore(1)
        self.client = validator.app.test_client()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_auto_scenario_routes_peppol_customization_id_to_peppol_config(self) -> None:
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_PEPPOL.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        validator.SCENARIOS_PEPPOL.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice><CustomizationID>urn:fdc:peppol.eu:2017:poacc:billing:3.0</CustomizationID></Invoice>")

        self.assertEqual(validator.SCENARIOS_PEPPOL, validator._scenario_path("auto", invoice))

    def test_auto_scenario_keeps_xrechnung_with_the_peppol_business_process(self) -> None:
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_PEPPOL.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        validator.SCENARIOS_PEPPOL.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text(
            "<Invoice><CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</CustomizationID>"
            "<ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</ProfileID></Invoice>"
        )

        self.assertEqual(validator.SCENARIOS_XR, validator._scenario_path("auto", invoice))

    def test_auto_scenario_without_a_known_profile_follows_the_peppol_identifiers(self) -> None:
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_PEPPOL.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        validator.SCENARIOS_PEPPOL.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice><ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</ProfileID></Invoice>")

        self.assertEqual(validator.SCENARIOS_PEPPOL, validator._scenario_path("auto", invoice))

    def test_explicit_xrechnung_scenario_is_not_overridden_by_peppol_detection(self) -> None:
        validator.SCENARIOS_XR.parent.mkdir(parents=True)
        validator.SCENARIOS_PEPPOL.parent.mkdir(parents=True)
        validator.SCENARIOS_XR.touch()
        validator.SCENARIOS_PEPPOL.touch()
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice><ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</ProfileID></Invoice>")

        self.assertEqual(validator.SCENARIOS_XR, validator._scenario_path("xrechnung", invoice))

    def test_large_content_length_returns_413(self) -> None:
        with patch.object(validator, "MAX_UPLOAD_BYTES", 1), patch.object(validator, "MAX_UPLOAD_MB", 1):
            validator.app.config["MAX_CONTENT_LENGTH"] = 1
            response = self.client.post("/validate", data=b"too large", content_type="application/octet-stream")
        validator.app.config["MAX_CONTENT_LENGTH"] = validator.MAX_UPLOAD_BYTES

        self.assertEqual(413, response.status_code)
        self.assertEqual("upload_too_large", response.json["error"])

    def test_busy_validator_returns_503(self) -> None:
        self.assertTrue(validator.WORK_SLOTS.acquire(blocking=False))
        try:
            response = self.client.post(
                "/validate",
                data={"file": (tempfile.SpooledTemporaryFile(), "invoice.xml")},
                content_type="multipart/form-data",
            )
        finally:
            validator.WORK_SLOTS.release()

        self.assertEqual(503, response.status_code)
        self.assertEqual("validator_busy", response.json["error"])

    def test_request_temp_directory_is_removed_after_validation(self) -> None:
        with patch.object(validator, "_run_kosit", return_value=validator._stage("kosit_schematron", "passed")), patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ):
            response = self.client.post(
                "/validate",
                data={"file": (tempfile.SpooledTemporaryFile(), "../invoice.xml"), "kind": "xml"},
                content_type="multipart/form-data",
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual([], list(self.root.iterdir()))

    def test_infrastructure_timeout_maps_to_504(self) -> None:
        stages = [validator._stage("pdfa3b", "failed", "veraPDF validation timed out", infrastructure_error="timeout")]
        self.assertEqual(504, validator._response_status(stages))

    def test_a_hybrid_document_is_one_call_kosit_on_the_xml_mustang_on_the_pdf(self) -> None:
        """One /validate request carries both artefacts of a hybrid invoice.

        KoSIT keeps judging the separately generated XML, while Mustang sees the
        PDF and can therefore report PDF/A, XMP and embedding findings. Both run
        exactly once — the plugin used to send two requests and throw the second
        Mustang run away.
        """
        hybrid = self.root.parent / f"{self.root.name}-hybrid.pdf"
        self.addCleanup(hybrid.unlink)
        self._write_pdf_with_attachment(hybrid, b"<Invoice/>")
        kosit_calls: list[str] = []
        mustang_calls: list[str] = []

        def fake_kosit(path, scenario, *args):  # noqa: ANN001, ANN002, ANN202 - test double
            kosit_calls.append(path.name)
            return validator._stage("kosit_schematron", "passed")

        def fake_mustang(path, *args):  # noqa: ANN001, ANN002, ANN202 - test double
            mustang_calls.append(path.name)
            stage = validator._stage("mustang_zugferd", "passed")
            stage["pdf_status"] = "valid"
            return stage

        with patch.object(validator, "_run_kosit", side_effect=fake_kosit), patch.object(
            validator, "_run_mustang", side_effect=fake_mustang
        ), patch.object(validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")):
            response = self.client.post(
                "/validate",
                data={
                    "file": (io.BytesIO(hybrid.read_bytes()), "invoice.pdf"),
                    "xml": (io.BytesIO(b"<Invoice/>"), "invoice.xml"),
                    "kind": "pdf",
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual(1, len(kosit_calls), "KoSIT must run exactly once, on the separate XML")
        self.assertTrue(kosit_calls[0].endswith(".xml"))
        self.assertEqual(["invoice.pdf"], mustang_calls, "Mustang must see the PDF, not the XML")

        stages = {stage["id"]: stage for stage in response.json["stages"]}
        self.assertEqual("valid", stages["mustang_zugferd"]["pdf_status"])
        self.assertIn("pdfa3b", stages)

    def _mustang_input(self, pdf: bytes, xml: bytes | None) -> tuple[list[bytes], dict]:
        """What Mustang is given for a kind=pdf request, and the stages of the answer."""
        seen: list[bytes] = []

        def fake_mustang(path, *args):  # noqa: ANN001, ANN002, ANN202 - test double
            seen.append(path.read_bytes())
            return validator._stage("mustang_zugferd", "passed")

        data: dict = {"file": (io.BytesIO(pdf), "invoice.pdf"), "kind": "pdf"}
        if xml is not None:
            data["xml"] = (io.BytesIO(xml), "invoice.xml")
        with patch.object(validator, "_run_kosit", return_value=validator._stage("kosit_schematron", "passed")), patch.object(
            validator, "_run_mustang", side_effect=fake_mustang
        ), patch.object(validator, "_run_verapdf", return_value=validator._stage("pdfa3b", "passed")):
            response = self.client.post("/validate", data=data, content_type="multipart/form-data")
        return seen, {stage["id"]: stage for stage in response.json["stages"]}

    def test_mustang_judges_the_xml_when_the_pdf_carries_no_invoice(self) -> None:
        """An XRechnung is an XML file with a plain PDF next to it.

        Mustang looks for ZUGFeRD metadata in every PDF it is given, so the
        plain PDF failed a valid invoice.
        """
        plain = (
            b"%PDF-1.7\n1 0 obj\n<< /Type /Metadata /Subtype /XML >>\nstream\n"
            b"<?xpacket begin=''?><x:xmpmeta xmlns:x='adobe:ns:meta/'/>\nendstream\nendobj\n%%EOF"
        )
        seen, stages = self._mustang_input(plain, b"<Invoice/>")

        self.assertEqual([b"<Invoice/>"], seen)
        self.assertIsNone(stages["mustang_zugferd"]["embedded_xml_matches"])
        self.assertIn("pdfa3b", stages, "The PDF itself is still checked for PDF/A.")

    def test_mustang_keeps_judging_a_pdf_that_came_without_an_xml(self) -> None:
        plain = b"%PDF-1.7\nno attachment here\n%%EOF"
        seen, _ = self._mustang_input(plain, None)

        self.assertEqual([plain], seen)

    def test_mustang_never_gets_an_accompanying_xml_with_a_doctype(self) -> None:
        seen, stages = self._mustang_input(b"%PDF-1.7\nno attachment here\n%%EOF", b'<!DOCTYPE a SYSTEM "x"><Invoice/>')

        self.assertEqual([], seen)
        self.assertEqual("failed", stages["kosit_schematron"]["status"])
        self.assertEqual("failed", stages["mustang_zugferd"]["status"])
        self.assertEqual([validator.DOCTYPE_REFUSED], stages["mustang_zugferd"]["messages"])

    def test_the_response_and_health_declare_the_contract_version(self) -> None:
        with patch.object(validator, "_run_kosit", return_value=validator._stage("kosit_schematron", "passed")), patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ):
            response = self.client.post(
                "/validate",
                data={"file": (io.BytesIO(b"<Invoice/>"), "invoice.xml"), "kind": "xml"},
                content_type="multipart/form-data",
            )

        self.assertEqual(validator.CONTRACT_VERSION, response.json["contract_version"])
        self.assertEqual(validator.CONTRACT_VERSION, validator._health_payload()["contract_version"])

    def test_embedded_and_separate_xml_are_compared_whitespace_insensitively(self) -> None:
        pdf = self.root / "hybrid.pdf"
        xml = self.root / "invoice.xml"
        xml.write_bytes(b"<Invoice>\n  <ID>1</ID>\n</Invoice>")
        self._write_pdf_with_attachment(pdf, b"<Invoice><ID>1</ID></Invoice>")

        self.assertTrue(validator._embedded_xml_matches(pdf, xml))

    def test_a_different_embedded_xml_is_reported_as_a_mismatch(self) -> None:
        pdf = self.root / "hybrid.pdf"
        xml = self.root / "invoice.xml"
        xml.write_bytes(b"<Invoice><ID>1</ID></Invoice>")
        self._write_pdf_with_attachment(pdf, b"<Invoice><ID>2</ID></Invoice>")

        self.assertFalse(validator._embedded_xml_matches(pdf, xml))

    def test_a_pdf_without_a_recoverable_attachment_answers_unknown(self) -> None:
        pdf = self.root / "plain.pdf"
        xml = self.root / "invoice.xml"
        pdf.write_bytes(b"%PDF-1.7\nno attachment here\n%%EOF")
        xml.write_bytes(b"<Invoice/>")

        self.assertIsNone(
            validator._embedded_xml_matches(pdf, xml),
            "An unreadable attachment must not be reported as a mismatch.",
        )

    def _write_pdf_with_attachment(self, pdf_path: Path, xml: bytes) -> None:
        """Minimal PDF-shaped file carrying one deflated EmbeddedFile stream."""
        payload = validator.zlib.compress(xml)
        pdf_path.write_bytes(
            b"%PDF-1.7\n"
            b"5 0 obj\n<< /Type /EmbeddedFile /Subtype /text#2Fxml /Filter /FlateDecode >>\nstream\n"
            + payload
            + b"\nendstream\nendobj\n%%EOF"
        )


FIXTURES = Path(__file__).parent / "fixtures"
CONTRACT = json.loads((FIXTURES / "profile-contract.json").read_text(encoding="utf-8"))


class ProfileContractTest(unittest.TestCase):
    """Guards the contract shared with the PHP BwpEinvoiceProfileMatrix."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_specification_ids_map_to_family_and_kosit_rule_set(self) -> None:
        for case in CONTRACT["specification_ids"]:
            with self.subTest(case["id"]):
                self.assertEqual(case["family"], validator._profile_family(case["id"]))
                self.assertEqual(case["kosit"], validator._kosit_scenario_for(case["id"]))

    def test_locations_are_summarised_as_document_areas(self) -> None:
        for case in CONTRACT["locations"]:
            with self.subTest(case["location"][:60]):
                self.assertEqual((case["area"], case["line"]), validator._location_area(case["location"]))

    def test_specification_id_is_read_from_cii_and_ubl(self) -> None:
        cii = self.root / "cii.xml"
        cii.write_text(
            '<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
            'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100">'
            "<rsm:ExchangedDocumentContext><ram:BusinessProcessSpecifiedDocumentContextParameter><ram:ID>P1</ram:ID>"
            "</ram:BusinessProcessSpecifiedDocumentContextParameter><ram:GuidelineSpecifiedDocumentContextParameter>"
            "<ram:ID>urn:cen.eu:en16931:2017</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter>"
            "</rsm:ExchangedDocumentContext><rsm:SupplyChainTradeTransaction/></rsm:CrossIndustryInvoice>"
        )
        ubl = self.root / "ubl.xml"
        ubl.write_text(
            '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
            'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
            "<cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID></Invoice>"
        )
        self.assertEqual("urn:cen.eu:en16931:2017", validator._specification_id(cii))
        self.assertEqual("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", validator._specification_id(ubl))

    def test_kosit_is_not_applicable_without_a_matching_rule_set(self) -> None:
        extended = self.root / "extended.xml"
        extended.write_text(
            '<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
            'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100">'
            "<rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter>"
            "<ram:ID>urn:cen.eu:en16931:2017#conformant#urn:factur-x.eu:1p0:extended</ram:ID>"
            "</ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext></rsm:CrossIndustryInvoice>"
        )
        with patch.object(validator, "KOSIT_JAR", self.root / "missing.jar"):
            stage = validator._run_kosit(extended, "auto")

        self.assertEqual("not_applicable", stage["status"])
        self.assertEqual("extended", stage["profile_family"])
        self.assertNotIn("infrastructure_error", stage)

    def test_mustang_reports_parse_into_findings(self) -> None:
        for name, expected in CONTRACT["mustang_reports"].items():
            with self.subTest(name):
                report = validator._parse_mustang_report((FIXTURES / "mustang" / name).read_bytes())
                self.assertIsNotNone(report)
                assert report is not None
                self.assertEqual(expected["status"], report["status"])
                self.assertEqual(expected["profile"], report["profile"])
                self.assertEqual(expected["pdf_status"], report["pdf_status"])
                severities = [f["severity"] for f in report["findings"]]
                self.assertEqual(expected["errors"], severities.count("error"))
                self.assertEqual(expected["warnings"], severities.count("warning"))
                self.assertEqual(expected["notices"], severities.count("notice"))
                first = next((f for f in report["findings"] if f["severity"] == "error"), None)
                if expected["first_error"] is None:
                    self.assertIsNone(first)
                    continue
                assert first is not None
                for key in ("rule_id", "message_id", "type", "area", "source"):
                    self.assertEqual(expected["first_error"][key], first[key], key)
                self.assertTrue(first["text"].startswith(expected["first_error"]["text_starts_with"]), first["text"])

    def test_notices_never_fail_the_mustang_stage(self) -> None:
        report = validator._parse_mustang_report((FIXTURES / "mustang" / "en16931-valid-notices.xml").read_bytes())
        assert report is not None
        stage = validator._mustang_stage_from_report(report)

        self.assertEqual("passed", stage["status"])
        self.assertEqual([], stage["messages"])
        self.assertEqual(11, len(stage["notices"]))
        self.assertTrue(all(not line.startswith("[main]") for line in stage["notices"]))

    def test_invalid_report_counts_real_errors_not_log_lines(self) -> None:
        report = validator._parse_mustang_report((FIXTURES / "mustang" / "en16931-invalid-xml.xml").read_bytes())
        assert report is not None
        stage = validator._mustang_stage_from_report(report)

        self.assertEqual("failed", stage["status"])
        self.assertEqual(2, len(stage["messages"]))
        self.assertTrue(stage["messages"][0].startswith("BR-CO-26: In order for the buyer"))
        self.assertEqual("en16931", stage["profile_family"])

    def test_a_pdf_part_that_misses_its_pdfa_flavour_names_the_rule(self) -> None:
        # Mustang writes the veraPDF result of the PDF part as plain text, not
        # as <error> elements: without reading it the stage failed without
        # saying why, next to an XML part without errors.
        report = validator._parse_mustang_report((FIXTURES / "mustang" / "en16931-invalid-pdfa-fonts.xml").read_bytes())
        assert report is not None
        stage = validator._mustang_stage_from_report(report)

        self.assertEqual("failed", stage["status"])
        self.assertEqual("", stage["reason"])
        self.assertEqual(1, len(stage["messages"]))
        self.assertTrue(stage["messages"][0].startswith("6.2.11.7.2-1: PDF/A-3U: The Font dictionary of all fonts"), stage["messages"][0])
        self.assertTrue(stage["messages"][0].endswith("(3 occurrences)"), stage["messages"][0])
        self.assertEqual(2, len(stage["notices"]))

    def test_mustang_2_27_reports_read_like_those_of_earlier_versions(self) -> None:
        # 2.27.0 puts the rule and its file in parentheses, writes the veraPDF
        # result of the PDF part as XML and names elements as Q{namespace}name.
        for name in ("en16931-invalid-xml-2.27.xml", "en16931-invalid-pdfa-2.27.xml"):
            report = validator._parse_mustang_report((FIXTURES / "mustang" / name).read_bytes())
            assert report is not None
            for finding in report["findings"]:
                self.assertNotRegex(finding["text"], r"\($|\[ID |/xslt/", name)
        pdf_errors = [f for f in report["findings"] if f["section"] == "pdf"]
        self.assertEqual(1, len(pdf_errors))
        self.assertTrue(pdf_errors[0]["text"].endswith("the content of the document (2 occurrences)"), pdf_errors[0]["text"])

    def test_binding_xrechnung_warnings_are_kept_as_warnings(self) -> None:
        report = validator._parse_mustang_report((FIXTURES / "mustang" / "xrechnung-invalid.xml").read_bytes())
        assert report is not None
        stage = validator._mustang_stage_from_report(report)

        self.assertEqual("failed", stage["status"])
        self.assertEqual(11, len(stage["messages"]))
        self.assertEqual(2, len(stage["warnings"]))
        self.assertIn("BR-DE-15", " ".join(stage["messages"]))

    def test_output_without_report_is_not_parseable(self) -> None:
        self.assertIsNone(validator._parse_mustang_report(b"[main] ERROR something broke"))

    def test_the_mustang_stage_carries_the_original_report_for_download(self) -> None:
        fixture = (FIXTURES / "mustang" / "en16931-invalid-pdf.xml").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "mustang-cli.jar"
            jar.write_bytes(b"jar")
            completed = validator.subprocess.CompletedProcess(
                args=[], returncode=255, stdout=b"[main] INFO log line before the report\n" + fixture, stderr=b""
            )
            with patch.object(validator, "MUSTANG_JAR", jar), patch.object(
                validator, "_run_tool", return_value=completed
            ):
                stage = validator._run_mustang(Path(tmp) / "invoice.pdf")

        self.assertEqual("failed", stage["status"])
        self.assertEqual(2, len(stage["messages"]))
        report = base64.b64decode(stage["report_xml_b64"])
        self.assertTrue(report.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n<validation'), report[:80])
        self.assertTrue(report.rstrip().endswith(b"</validation>"))
        self.assertNotIn(b"[main]", report)


class OcrEndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        validator.TEMP_ROOT = self.root
        validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True
        validator.WORK_SLOTS = validator.threading.BoundedSemaphore(1)
        self.client = validator.app.test_client()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_missing_file_returns_400(self) -> None:
        response = self.client.post("/ocr", data={}, content_type="multipart/form-data")
        self.assertEqual(400, response.status_code)
        self.assertEqual("missing_file", response.json["error"])

    def test_invalid_kind_returns_400(self) -> None:
        response = self.client.post(
            "/ocr",
            data={"file": (tempfile.SpooledTemporaryFile(), "receipt.png"), "kind": "invalid"},
            content_type="multipart/form-data",
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual("invalid_kind", response.json["error"])

    def test_unauthorized_returns_401(self) -> None:
        validator.TOKEN = "secret"
        try:
            response = self.client.post(
                "/ocr",
                data={"file": (tempfile.SpooledTemporaryFile(), "receipt.png")},
                content_type="multipart/form-data",
            )
        finally:
            validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True
        self.assertEqual(401, response.status_code)

    def test_busy_returns_503(self) -> None:
        self.assertTrue(validator.WORK_SLOTS.acquire(blocking=False))
        try:
            response = self.client.post(
                "/ocr",
                data={"file": (tempfile.SpooledTemporaryFile(), "receipt.png")},
                content_type="multipart/form-data",
            )
        finally:
            validator.WORK_SLOTS.release()
        self.assertEqual(503, response.status_code)
        self.assertEqual("ocr_busy", response.json["error"])

    def test_image_ocr_returns_text(self) -> None:
        with patch.object(validator, "_run_tesseract_image", return_value="Rechnung 42"):
            response = self.client.post(
                "/ocr",
                data={"file": (io.BytesIO(TINY_PNG), "receipt.png"), "kind": "image"},
                content_type="multipart/form-data",
            )
        self.assertEqual(200, response.status_code)
        self.assertEqual("Rechnung 42", response.json["text"])

    def test_pdf_ocr_returns_text(self) -> None:
        with patch.object(validator, "_ocr_pdf", return_value="Betrag 99,00 EUR"):
            response = self.client.post(
                "/ocr",
                data={"file": (tempfile.SpooledTemporaryFile(), "receipt.pdf"), "kind": "pdf"},
                content_type="multipart/form-data",
            )
        self.assertEqual(200, response.status_code)
        self.assertEqual("Betrag 99,00 EUR", response.json["text"])

    def test_auto_kind_detects_pdf_from_extension(self) -> None:
        calls: list[str] = []

        def fake_ocr_pdf(pdf_path, work_dir, lang, *args):
            calls.append("pdf")
            return "page1"

        with patch.object(validator, "_ocr_pdf", side_effect=fake_ocr_pdf):
            self.client.post(
                "/ocr",
                data={"file": (tempfile.SpooledTemporaryFile(), "doc.pdf"), "kind": "auto"},
                content_type="multipart/form-data",
            )
        self.assertEqual(["pdf"], calls)

    def test_tesseract_runtime_error_returns_422(self) -> None:
        with patch.object(validator, "_run_tesseract_image", side_effect=RuntimeError("tesseract exited 1")):
            response = self.client.post(
                "/ocr",
                data={"file": (io.BytesIO(TINY_PNG), "receipt.png"), "kind": "image"},
                content_type="multipart/form-data",
            )
        self.assertEqual(422, response.status_code)
        self.assertEqual("ocr_failed", response.json["error"])

    def test_temp_directory_cleaned_up_after_ocr(self) -> None:
        with patch.object(validator, "_run_tesseract_image", return_value="text"):
            self.client.post(
                "/ocr",
                data={"file": (io.BytesIO(TINY_PNG), "receipt.png"), "kind": "image"},
                content_type="multipart/form-data",
            )
        self.assertEqual([], list(self.root.iterdir()))

    def test_unsafe_lang_is_sanitized(self) -> None:
        captured_langs: list[str] = []

        def fake_tesseract(image_path, lang, *args):
            captured_langs.append(lang)
            return "text"

        with patch.object(validator, "_run_tesseract_image", side_effect=fake_tesseract):
            self.client.post(
                "/ocr",
                data={"file": (io.BytesIO(TINY_PNG), "r.png"), "kind": "image", "lang": "../../etc/passwd"},
                content_type="multipart/form-data",
            )
        self.assertEqual(["deu+eng"], captured_langs)

    def test_valid_custom_lang_is_forwarded(self) -> None:
        captured_langs: list[str] = []

        def fake_tesseract(image_path, lang, *args):
            captured_langs.append(lang)
            return "text"

        with patch.object(validator, "_run_tesseract_image", side_effect=fake_tesseract):
            self.client.post(
                "/ocr",
                data={"file": (io.BytesIO(TINY_PNG), "r.png"), "kind": "image", "lang": "eng"},
                content_type="multipart/form-data",
            )
        self.assertEqual(["eng"], captured_langs)



class TesseractBlockReadingTest(unittest.TestCase):
    """A photo of a till receipt read without its column of amounts is read again as one block."""

    LOST = "FRISCHMARKT\nKaffee 1kg\nSUMME EUR\nGeg. BAR EUR\nDatum: 03.11.2026\n"
    BLOCK = "FRISCHMARKT\nKaffee 1kg 13,99 A\nSUMME EUR 25,88\nGeg. BAR EUR 30,00\nDatum: 03.11.2026\n"

    def _runs(self, outputs: list[str]):
        calls: list[list[str]] = []

        def fake_tool(cmd, budget, limit):
            calls.append(cmd)
            return validator.ToolRun(0, outputs[len(calls) - 1].encode(), b"", False)

        return calls, fake_tool

    def test_a_total_without_its_amount_is_read_again_as_one_block(self) -> None:
        calls, fake_tool = self._runs([self.LOST, self.BLOCK])
        with patch.object(validator, "_ocr_tool", side_effect=fake_tool):
            text = validator._run_tesseract_image(Path("receipt.jpg"), "deu+eng")
        self.assertEqual(["4", "6"], [cmd[cmd.index("--psm") + 1] for cmd in calls])
        self.assertEqual(self.BLOCK, text)

    def test_the_first_reading_stays_when_the_block_holds_no_more_amounts(self) -> None:
        calls, fake_tool = self._runs([self.LOST, "FRISCHMARKT\nSUMME EUR\n"])
        with patch.object(validator, "_ocr_tool", side_effect=fake_tool):
            text = validator._run_tesseract_image(Path("receipt.jpg"), "deu+eng")
        self.assertEqual(2, len(calls))
        self.assertEqual(self.LOST, text)

    def test_a_block_with_as_many_amounts_is_kept_when_its_totals_keep_them(self) -> None:
        # A photographed invoice: mode 4 lists the amounts of the totals as a
        # column of their own, away from their labels.
        detached = "Nettobetrag\nRechnungsbetrag\nZahlbar innerhalb von 30 Tagen\n461,00 \u20ac\n544,51 \u20ac\n"
        joined = "Nettobetrag 461,00 \u20ac\nRechnungsbetrag 544,51 \u20ac\nZahlbar innerhalb von 30 Tagen\n"
        calls, fake_tool = self._runs([detached, joined])
        with patch.object(validator, "_ocr_tool", side_effect=fake_tool):
            text = validator._run_tesseract_image(Path("invoice.jpg"), "deu+eng")
        self.assertEqual(2, len(calls))
        self.assertEqual(joined, text)

    def test_a_complete_reading_is_not_repeated(self) -> None:
        calls, fake_tool = self._runs(["Gesamtbetrag 1.341,84 \u20ac\nPos. Bezeichnung Menge Einzelpreis Gesamt\n"])
        with patch.object(validator, "_ocr_tool", side_effect=fake_tool):
            validator._run_tesseract_image(Path("invoice.jpg"), "deu+eng")
        self.assertEqual(1, len(calls))

    def test_an_amount_alone_on_the_next_line_belongs_to_the_total(self) -> None:
        self.assertFalse(validator._lost_total_amounts("Total EUR\n27.00\nThank you!"))
        self.assertTrue(validator._lost_total_amounts("Total EUR\nincl. 7% VAT 1.77"))

    def test_the_first_reading_stays_when_the_budget_is_spent(self) -> None:
        def fake_tool(cmd, budget, limit):
            if cmd[cmd.index("--psm") + 1] == "6":
                raise validator.BudgetExhausted
            return validator.ToolRun(0, self.LOST.encode(), b"", False)

        with patch.object(validator, "_ocr_tool", side_effect=fake_tool):
            self.assertEqual(self.LOST, validator._run_tesseract_image(Path("receipt.jpg"), "deu+eng"))

if __name__ == "__main__":
    unittest.main()
