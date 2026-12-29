"""Verdicts, uploads, time budgets and resource bounds of the validator service.

- A Mustang report counts only when it is complete and states a known
  verdict; a cut, empty or unknown report is no pass.
- A missing KoSIT rule set is a service fault, not a rejected invoice.
- Every multipart field is stored under a path of its own, so a companion XML
  never overwrites the uploaded PDF, whatever the client calls the files.
- /validate and /ocr answer without a token only in the explicit development
  mode; /health stays reachable, but only the token holder reads its details.
- One request has one wall-clock budget across all its tools, and the OCR of a
  PDF has one budget across rendering and every page.
- /validate and /ocr share one capacity; tool output, rendered pages and image
  sizes are bounded; a timed-out tool leaves no process behind; directories a
  killed worker left behind are swept.
- Missing OCR binaries and other faults answer with a JSON error that carries
  no process output.
"""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "app.py"
FIXTURES = Path(__file__).parent / "fixtures"


def load_app(name: str, **env: str):  # noqa: ANN201 - module object
    """Import app.py afresh under the given environment."""
    values = {"BWP_VALIDATOR_TOKEN": "", "BWP_VALIDATOR_ALLOW_UNAUTHENTICATED": ""}
    values.update(env)
    with patch.dict(os.environ, values, clear=False):
        spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


validator = load_app("validator_app_contract")


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00\x00")) + chunk(b"IEND", b"")


def jpeg(width: int, height: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def tiff(*pages: tuple[int, int]) -> bytes:
    """Little-endian TIFF with one IFD (width, height) per page."""
    data = bytearray(b"II*\x00" + struct.pack("<I", 8))
    for index, (width, height) in enumerate(pages):
        offset = len(data)
        next_offset = offset + 2 + 2 * 12 + 4 if index < len(pages) - 1 else 0
        data += struct.pack("<H", 2)
        data += struct.pack("<HHII", 256, 4, 1, width)
        data += struct.pack("<HHII", 257, 4, 1, height)
        data += struct.pack("<I", next_offset)
    return bytes(data)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        validator.TEMP_ROOT = self.root
        validator.KOSIT_JAR = self.root / "validationtool.jar"
        validator.MUSTANG_JAR = self.root / "mustang-cli.jar"
        validator.VERAPDF_BIN = self.root / "verapdf"
        validator.SCENARIOS_XR = self.root / "scenarios/xrechnung/scenarios.xml"
        validator.SCENARIOS_PEPPOL = self.root / "scenarios/peppol-bis/scenarios.xml"
        validator.TOKEN = ""
        validator.ALLOW_UNAUTHENTICATED = True
        validator.WORK_SLOTS = threading.BoundedSemaphore(1)
        self.client = validator.app.test_client()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _tools_present(self) -> None:
        for path in (validator.KOSIT_JAR, validator.MUSTANG_JAR, validator.VERAPDF_BIN, validator.SCENARIOS_XR):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"tool")


class MustangVerdictTest(ServiceTestCase):
    """B06: no complete report with a known verdict, no pass."""

    def test_reports_without_a_stated_verdict_are_no_report(self) -> None:
        for case, stdout in {
            "empty root": b"<validation/>",
            "unknown summary": b'<validation><summary status="unknown"/></validation>',
            "empty status": b'<validation><summary status=""/></validation>',
            "summary only in a section": b'<validation><xml><summary status="valid"/></xml></validation>',
            "cut off": b'<validation><summary status="valid"/><xml><info>cut off',
            "foreign root": b'<validationReport><summary status="valid"/></validationReport>',
            "unknown section status": b'<validation><pdf><summary status="maybe"/></pdf><summary status="valid"/></validation>',
            "undeclared entity": b'<!DOCTYPE validation [<!ENTITY x "y">]><validation><xml><messages><error>&x;</error></messages></xml><summary status="valid"/></validation>',
            "log line only": b"[main] ERROR something broke",
        }.items():
            with self.subTest(case):
                self.assertIsNone(validator._parse_mustang_report(stdout))

    def test_an_incomplete_report_is_an_unavailable_stage_not_a_pass(self) -> None:
        validator.MUSTANG_JAR.write_bytes(b"jar")
        for stdout in (b"<validation/>", b'<validation><summary status="valid"/><xml><info>cut off'):
            with self.subTest(stdout=stdout), patch.object(
                validator, "_run_tool", return_value=subprocess.CompletedProcess([], 0, stdout, b"")
            ):
                stage = validator._run_mustang(self.root / "invoice.xml")
            self.assertEqual("failed", stage["status"])
            self.assertEqual("validator_process", stage.get("infrastructure_error"))

    def test_an_invalid_pdf_part_fails_the_stage_although_the_summary_is_valid(self) -> None:
        stdout = (
            b'<validation><pdf><summary status="invalid"/></pdf>'
            b'<xml><summary status="valid"/></xml><summary status="valid"/></validation>'
        )
        report = validator._parse_mustang_report(stdout)
        self.assertIsNotNone(report)
        stage = validator._mustang_stage_from_report(report)
        self.assertEqual("failed", stage["status"])
        self.assertNotIn("infrastructure_error", stage)

    def test_a_valid_report_with_notices_only_passes(self) -> None:
        report = validator._parse_mustang_report((FIXTURES / "mustang" / "en16931-valid-notices.xml").read_bytes())
        self.assertIsNotNone(report)
        self.assertEqual("passed", validator._mustang_stage_from_report(report)["status"])

    def test_real_errors_fail_and_unicode_text_survives(self) -> None:
        stdout = (
            '<validation><xml><messages><error type="4" location="/x">[BR-01] Prüfung € 日本 fehlgeschlagen</error>'
            '</messages><summary status="invalid"/></xml><summary status="invalid"/></validation>'
        ).encode("utf-8")
        report = validator._parse_mustang_report(stdout)
        self.assertIsNotNone(report)
        stage = validator._mustang_stage_from_report(report)
        self.assertEqual("failed", stage["status"])
        self.assertIn("Prüfung € 日本", stage["messages"][0])

    def test_a_report_cut_by_the_output_limit_is_no_report(self) -> None:
        validator.MUSTANG_JAR.write_bytes(b"jar")
        fixture = (FIXTURES / "mustang" / "en16931-valid-notices.xml").read_bytes()
        cut = validator.ToolRun(0, fixture, b"", True)
        with patch.object(validator, "_run_tool", return_value=cut):
            stage = validator._run_mustang(self.root / "invoice.xml")
        self.assertEqual("validator_process", stage.get("infrastructure_error"))


class KositInfrastructureTest(ServiceTestCase):
    """B08: a missing rule set says nothing about the invoice."""

    def test_missing_scenarios_are_a_missing_artifact(self) -> None:
        validator.KOSIT_JAR.write_bytes(b"jar")
        invoice = self.root / "invoice.xml"
        invoice.write_text("<Invoice/>")

        stage = validator._run_kosit_stage(invoice, "xrechnung", "urn:cen.eu:en16931:2017")

        self.assertEqual("failed", stage["status"])
        self.assertEqual("missing_artifact", stage.get("infrastructure_error"))
        self.assertEqual(502, validator._response_status([stage]))


class UploadPathTest(ServiceTestCase):
    """B11: each multipart field has a path of its own."""

    def _validate_pdf(self, pdf_name: str | None, xml_name: str | None) -> tuple[dict, dict]:
        seen: dict[str, bytes] = {}

        def fake_kosit(path, scenario, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            seen["kosit"] = Path(path).read_bytes()
            return validator._stage("kosit_schematron", "passed")

        def fake_mustang(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            seen["mustang"] = Path(path).read_bytes()
            return validator._stage("mustang_zugferd", "passed")

        def fake_verapdf(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            seen["verapdf"] = Path(path).read_bytes()
            return validator._stage("pdfa3b", "passed")

        # A hybrid PDF: one without an attached invoice would leave Mustang the XML.
        hybrid = b"%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile >>\nstream\n<Invoice/>\nendstream\nendobj\n%%EOF\n"
        pdf = (io.BytesIO(hybrid), pdf_name if pdf_name is not None else "")
        xml = (io.BytesIO(b"<Invoice/>"), xml_name) if xml_name is not None else (io.BytesIO(b"<Invoice/>"), "")
        with patch.object(validator, "_run_kosit", side_effect=fake_kosit), patch.object(
            validator, "_run_mustang", side_effect=fake_mustang
        ), patch.object(validator, "_run_verapdf", side_effect=fake_verapdf):
            response = self.client.post(
                "/validate", data={"kind": "pdf", "file": pdf, "xml": xml}, content_type="multipart/form-data"
            )
        return response.json, seen

    def test_the_companion_xml_never_overwrites_the_pdf(self) -> None:
        for pdf_name, xml_name in (
            ("xml-invoice.xml", "invoice.xml"),
            ("invoice.xml", "invoice.xml"),
            ("xml-a.pdf", "a.pdf"),
            ("../../xml-r.xml", "../r.xml"),
            ("Rechnung ü.pdf", "Rechnung ü.pdf"),
            (None, None),
        ):
            with self.subTest(pdf=pdf_name, xml=xml_name):
                payload, seen = self._validate_pdf(pdf_name, xml_name)
                self.assertTrue(seen["mustang"].startswith(b"%PDF"), seen)
                self.assertTrue(seen["verapdf"].startswith(b"%PDF"), seen)
                self.assertEqual(b"<Invoice/>", seen["kosit"])
                self.assertEqual({"kosit_schematron", "mustang_zugferd", "pdfa3b"}, {s["id"] for s in payload["stages"]})
        self.assertEqual([], list(self.root.iterdir()))

    def test_parallel_requests_judge_their_own_bytes(self) -> None:
        validator.WORK_SLOTS = threading.BoundedSemaphore(2)
        barrier = threading.Barrier(2, timeout=5)
        seen: dict[str, bytes] = {}

        def fake_kosit(path, scenario, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            content = Path(path).read_bytes()
            barrier.wait()
            seen[content.decode()] = Path(path).read_bytes()
            return validator._stage("kosit_schematron", "passed")

        def post(body: bytes) -> None:
            client = validator.app.test_client()
            client.post("/validate", data={"kind": "xml", "file": (io.BytesIO(body), "invoice.xml")}, content_type="multipart/form-data")

        with patch.object(validator, "_run_kosit", side_effect=fake_kosit), patch.object(
            validator, "_run_mustang", return_value=validator._stage("mustang_zugferd", "passed")
        ):
            threads = [threading.Thread(target=post, args=(body,)) for body in (b"<A/>", b"<B/>")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        self.assertEqual({"<A/>": b"<A/>", "<B/>": b"<B/>"}, seen)

    def test_a_failing_tool_answers_json_and_cleans_up(self) -> None:
        with patch.object(validator, "_run_kosit", side_effect=ValueError("boom")):
            response = self.client.post(
                "/validate", data={"kind": "xml", "file": (io.BytesIO(b"<Invoice/>"), "invoice.xml")}, content_type="multipart/form-data"
            )
        self.assertEqual(500, response.status_code)
        self.assertEqual("internal_error", response.json["error"])
        self.assertNotIn("boom", response.get_data(as_text=True))
        self.assertEqual([], list(self.root.iterdir()))
        self.assertTrue(validator.WORK_SLOTS.acquire(blocking=False), "the slot was released")
        validator.WORK_SLOTS.release()


class AuthModeTest(unittest.TestCase):
    """B12: no token means no open service unless development mode is explicit."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env = {"BWP_VALIDATOR_TEMP_DIR": self.temp_dir.name}

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _post(self, module, path: str, headers: dict | None = None):  # noqa: ANN001, ANN202
        data = {"file": (io.BytesIO(b"<Invoice/>"), "invoice.xml")}
        with patch.object(module, "_run_kosit", return_value=module._stage("kosit_schematron", "passed")), patch.object(
            module, "_run_mustang", return_value=module._stage("mustang_zugferd", "passed")
        ):
            return module.app.test_client().post(path, data=data, content_type="multipart/form-data", headers=headers or {})

    def test_without_token_the_protected_routes_refuse_and_health_answers(self) -> None:
        for token in ("", "   ", "\t\n"):
            with self.subTest(token=repr(token)):
                module = load_app("validator_app_no_token", BWP_VALIDATOR_TOKEN=token, **self.env)
                for path in ("/validate", "/ocr"):
                    response = self._post(module, path)
                    self.assertEqual(503, response.status_code, path)
                    self.assertEqual("auth_not_configured", response.json["error"])
                health = module.app.test_client().get("/health")
                self.assertEqual(503, health.status_code)
                self.assertEqual({"ok": False}, health.json)
                self.assertEqual("missing_token", module._health_payload()["auth"])

    def _health(self, module, headers: dict | None = None):  # noqa: ANN001, ANN202
        # A ready container: the bare readiness and the details agree.
        with patch.object(module, "_health_payload", return_value={**module._health_payload(), "ok": True, "java": True}), patch.object(
            module, "_ready", return_value=True
        ):
            return module.app.test_client().get("/health", headers=headers or {})

    def test_health_tells_a_caller_without_the_token_only_whether_it_is_ready(self) -> None:
        module = load_app("validator_app_health", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        for headers in (None, {"Authorization": "Bearer wrong"}, {"Authorization": "s3cret"}, {"Authorization": "Bearer s3creté"}):
            with self.subTest(headers=headers):
                response = self._health(module, headers)
                self.assertEqual(200, response.status_code)
                self.assertEqual({"ok": True}, response.json)

    def test_health_gives_the_token_holder_the_details(self) -> None:
        module = load_app("validator_app_health_token", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        response = self._health(module, {"Authorization": "Bearer s3cret"})
        self.assertEqual(200, response.status_code)
        for key in ("contract_version", "auth", "java", "provenance", "job_budget_seconds", "ocr_ready"):
            self.assertIn(key, response.json)
        self.assertEqual("token", response.json["auth"])

    def test_health_reports_unreadiness_to_everyone_without_details(self) -> None:
        module = load_app("validator_app_health_unready", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        # No Java on the path: the tools cannot run, whoever asks.
        with patch.object(module.shutil, "which", side_effect=lambda name: None if name == "java" else "/usr/bin/" + name):
            anonymous = module.app.test_client().get("/health")
            holder = module.app.test_client().get("/health", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual((503, {"ok": False}), (anonymous.status_code, anonymous.json))
        self.assertEqual(503, holder.status_code)
        self.assertFalse(holder.json["java"])

    def test_development_mode_shows_the_details_without_token(self) -> None:
        module = load_app("validator_app_health_dev", BWP_VALIDATOR_ALLOW_UNAUTHENTICATED="1", **self.env)
        response = self._health(module)
        self.assertEqual("development", response.json["auth"])
        self.assertIn("provenance", response.json)

    def test_every_route_but_health_needs_the_token(self) -> None:
        """A route added later is protected without asking for it."""
        module = load_app("validator_app_default_deny", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        self.assertEqual(frozenset({"health"}), module.PUBLIC_ENDPOINTS)
        rules = [rule for rule in module.app.url_map.iter_rules() if rule.endpoint != "health"]
        self.assertTrue(rules)
        client = module.app.test_client()
        for rule in rules:
            for method in sorted(rule.methods - {"OPTIONS", "HEAD"}):
                with self.subTest(rule=rule.rule, method=method):
                    response = client.open(rule.rule, method=method, headers={"Authorization": "Bearer wrong"})
                    self.assertEqual(401, response.status_code)

    def test_a_route_registered_later_is_protected_too(self) -> None:
        module = load_app("validator_app_new_route", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        module.app.add_url_rule("/added-later", "added_later", lambda: {"secret": True})
        client = module.app.test_client()
        self.assertEqual(401, client.get("/added-later").status_code)
        self.assertEqual(200, client.get("/added-later", headers={"Authorization": "Bearer s3cret"}).status_code)

    def test_unknown_paths_do_not_tell_a_caller_without_the_token_what_exists(self) -> None:
        module = load_app("validator_app_unknown", BWP_VALIDATOR_TOKEN="s3cret", **self.env)
        client = module.app.test_client()
        for path in ("/", "/static/app.py", "/admin", "/validate/../app.py"):
            with self.subTest(path=path):
                self.assertEqual(401, client.get(path).status_code)
        self.assertEqual(404, client.get("/admin", headers={"Authorization": "Bearer s3cret"}).status_code)

    def test_without_a_token_of_its_own_every_route_but_health_is_refused(self) -> None:
        module = load_app("validator_app_unknown_no_token", **self.env)
        response = module.app.test_client().get("/anything")
        self.assertEqual(503, response.status_code)
        self.assertEqual("auth_not_configured", response.json["error"])

    def test_development_mode_serves_without_token(self) -> None:
        module = load_app("validator_app_dev", BWP_VALIDATOR_ALLOW_UNAUTHENTICATED="1", **self.env)
        self.assertEqual(200, self._post(module, "/validate").status_code)
        self.assertEqual("development", module._health_payload()["auth"])

    def test_a_token_is_required_and_compared_exactly(self) -> None:
        module = load_app("validator_app_token", BWP_VALIDATOR_TOKEN=" s3cret ", BWP_VALIDATOR_ALLOW_UNAUTHENTICATED="1", **self.env)
        self.assertEqual(401, self._post(module, "/validate").status_code)
        self.assertEqual(401, self._post(module, "/validate", {"Authorization": "Bearer wrong"}).status_code)
        self.assertEqual(401, self._post(module, "/validate", {"Authorization": "Bearer s3creté"}).status_code)
        self.assertEqual(200, self._post(module, "/validate", {"Authorization": "Bearer s3cret"}).status_code)
        self.assertEqual("token", module._health_payload()["auth"])


class JobBudgetTest(ServiceTestCase):
    """B10: one wall-clock budget per request, handed down to every tool."""

    def setUp(self) -> None:
        super().setUp()
        self._tools_present()
        self.clock = FakeClock()
        self.timeouts: list[tuple[str, float]] = []
        self.durations = {"java": 100.0, "verapdf": 10.0}

    def fake_run_tool(self, cmd, timeout, **kwargs):  # noqa: ANN001, ANN003, ANN201
        tool = "verapdf" if cmd[0].endswith("verapdf") else ("kosit" if "-s" in cmd else "mustang")
        self.timeouts.append((tool, timeout))
        duration = self.durations.get(tool, self.durations["java"])
        if duration > timeout:
            self.clock.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        self.clock.now += duration
        if tool == "kosit":
            out_dir = Path(cmd[cmd.index("-o") + 1])
            shutil.copy(FIXTURES / "kosit" / "kosit-1.6.2-accepted-report.xml", out_dir / "invoice-report.xml")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if tool == "mustang":
            return subprocess.CompletedProcess(cmd, 0, (FIXTURES / "mustang" / "en16931-valid-notices.xml").read_bytes(), b"")
        return subprocess.CompletedProcess(cmd, 0, b'<report><validationReport isCompliant="true"/></report>', b"")

    def _post_pdf(self, extra: dict | None = None):  # noqa: ANN202
        data = {
            "kind": "pdf",
            "scenario": "en16931",
            "file": (io.BytesIO(b"%PDF-1.7\n%%EOF\n"), "invoice.pdf"),
            "xml": (io.BytesIO(b"<Invoice/>"), "invoice.xml"),
        }
        data.update(extra or {})
        with patch.object(validator, "_now", self.clock), patch.object(validator, "_run_tool", side_effect=self.fake_run_tool), patch.object(
            validator, "KOSIT_TIMEOUT", 120
        ), patch.object(validator, "MUSTANG_TIMEOUT", 120), patch.object(validator, "VERAPDF_TIMEOUT", 120), patch.object(
            validator, "JOB_BUDGET", 150
        ):
            return self.client.post("/validate", data=data, content_type="multipart/form-data")

    def test_later_tools_get_what_is_left_and_an_exhausted_budget_skips_the_rest(self) -> None:
        response = self._post_pdf()
        stages = {stage["id"]: stage for stage in response.json["stages"]}

        self.assertEqual([("kosit", 120), ("mustang", 50)], self.timeouts)
        self.assertEqual("passed", stages["kosit_schematron"]["status"])
        self.assertEqual("timeout", stages["mustang_zugferd"].get("infrastructure_error"))
        self.assertEqual("timeout", stages["pdfa3b"].get("infrastructure_error"))
        self.assertIn("time budget", stages["pdfa3b"]["reason"])
        self.assertEqual(504, response.status_code)

    def test_the_client_deadline_shortens_the_budget(self) -> None:
        self.durations = {"java": 10.0, "verapdf": 3.0}
        response = self._post_pdf({"deadline_seconds": "25"})

        self.assertEqual([("kosit", 25), ("mustang", 15), ("verapdf", 5)], self.timeouts)
        self.assertEqual(200, response.status_code)

    def test_a_nonsense_deadline_keeps_the_service_budget(self) -> None:
        self.durations = {"java": 1.0, "verapdf": 1.0}
        for value in ("abc", "-5", "0", "999999"):
            self.timeouts = []
            with self.subTest(value=value):
                self._post_pdf({"deadline_seconds": value})
                self.assertEqual(("kosit", 120), self.timeouts[0])

    def test_ocr_of_a_pdf_has_one_budget_across_rendering_and_pages(self) -> None:
        clock = FakeClock()
        calls: list[tuple[str, float]] = []

        def fake_run_tool(cmd, timeout, **kwargs):  # noqa: ANN001, ANN003, ANN202
            calls.append((cmd[0], timeout))
            if cmd[0] == "pdftoppm":
                clock.now += 10
                prefix = Path(cmd[-1])
                for page in range(1, 6):
                    (prefix.parent / f"page-{page}.ppm").write_bytes(b"P6")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            if 20 > timeout:
                clock.now += timeout
                raise subprocess.TimeoutExpired(cmd, timeout)
            clock.now += 20
            return subprocess.CompletedProcess(cmd, 0, b"text", b"")

        with patch.object(validator, "_now", clock), patch.object(validator, "_run_tool", side_effect=fake_run_tool), patch.object(
            validator, "OCR_TIMEOUT", 60
        ):
            response = self.client.post(
                "/ocr", data={"kind": "pdf", "file": (io.BytesIO(b"%PDF-1.7\n"), "scan.pdf")}, content_type="multipart/form-data"
            )

        self.assertEqual(504, response.status_code)
        self.assertEqual("ocr_timeout", response.json["error"])
        self.assertEqual([("pdftoppm", 60), ("tesseract", 50), ("tesseract", 30), ("tesseract", 10)], calls)
        self.assertEqual([], list(self.root.glob("ocr-*")))


class ResourceBoundsTest(ServiceTestCase):
    """H01: shared capacity, bounded output, bounded images, no stray processes."""

    def test_validation_and_ocr_share_one_capacity(self) -> None:
        self.assertTrue(validator.WORK_SLOTS.acquire(blocking=False))
        try:
            response = self.client.post(
                "/ocr", data={"kind": "image", "file": (io.BytesIO(png(10, 10)), "r.png")}, content_type="multipart/form-data"
            )
        finally:
            validator.WORK_SLOTS.release()
        self.assertEqual(503, response.status_code)
        self.assertEqual("ocr_busy", response.json["error"])

    def test_tool_output_is_bounded_and_flagged(self) -> None:
        run = validator._run_tool(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 300000); sys.stderr.write('e' * 300000)"],
            30,
            stdout_limit=1000,
        )
        self.assertEqual(0, run.returncode)
        self.assertEqual(1000, len(run.stdout))
        self.assertTrue(run.stdout_truncated)
        self.assertLessEqual(len(run.stderr), validator.STDERR_MAX_BYTES)

    def test_every_tool_process_runs_without_the_base64_intrinsic(self) -> None:
        script = "import os; print(os.environ['JAVA_TOOL_OPTIONS'])"
        cases = {
            None: "-XX:-UseBASE64Intrinsics",
            "-Xmx512m": "-Xmx512m -XX:-UseBASE64Intrinsics",
            "-XX:+UseBASE64Intrinsics -Xmx512m": "-Xmx512m -XX:-UseBASE64Intrinsics",
        }
        for configured, expected in cases.items():
            env = {key: value for key, value in os.environ.items() if key != "JAVA_TOOL_OPTIONS"}
            if configured is not None:
                env["JAVA_TOOL_OPTIONS"] = configured
            with self.subTest(configured=configured), patch.dict(os.environ, env, clear=True):
                run = validator._run_tool([sys.executable, "-c", script], 30)
                self.assertEqual(expected, run.stdout.decode().strip())

    def test_a_timed_out_tool_leaves_no_process_behind(self) -> None:
        pid_file = self.root / "child.pid"
        script = f"sleep 30 & echo $! > {pid_file}; wait"
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            validator._run_tool(["sh", "-c", script], 0.5)
        self.assertLess(time.monotonic() - started, 10)
        child = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            try:
                with open(f"/proc/{child}/stat", encoding="ascii") as handle:
                    if handle.read().split()[2] == "Z":
                        break
            except (FileNotFoundError, ProcessLookupError):
                # The process ended between the signal probe and the read.
                break
            time.sleep(0.05)
        else:
            self.fail("the child of the timed-out tool is still running")

    def test_oversized_and_unknown_images_never_reach_tesseract(self) -> None:
        cases = {
            "huge png": (png(50000, 50000), 413, "image_too_large"),
            "huge jpeg": (jpeg(60000, 60000), 413, "image_too_large"),
            "too many tiff pages": (tiff(*[(10, 10)] * (validator.OCR_MAX_PAGES + 1)), 413, "image_too_large"),
            "huge tiff page": (tiff((10, 10), (60000, 60000)), 413, "image_too_large"),
            "gif": (b"GIF89a\x10\x00\x10\x00", 415, "unsupported_image"),
            "empty": (b"", 415, "unsupported_image"),
        }
        for case, (body, status, error) in cases.items():
            with self.subTest(case), patch.object(validator, "_run_tool") as run_tool:
                response = self.client.post(
                    "/ocr", data={"kind": "image", "file": (io.BytesIO(body), "r.img")}, content_type="multipart/form-data"
                )
                self.assertEqual(status, response.status_code)
                self.assertEqual(error, response.json["error"])
                run_tool.assert_not_called()

    def test_small_images_are_read(self) -> None:
        exif = b"\xff\xe1" + struct.pack(">H", 65535) + b"\x00" * 65533
        large_metadata = jpeg(800, 600)[:20] + exif * 3 + jpeg(800, 600)[20:]
        for case, body in {"png": png(800, 600), "jpeg": jpeg(800, 600), "jpeg behind metadata": large_metadata, "tiff": tiff((800, 600), (800, 600))}.items():
            with self.subTest(case), patch.object(
                validator, "_run_tool", return_value=subprocess.CompletedProcess([], 0, b"Rechnung", b"")
            ):
                response = self.client.post(
                    "/ocr", data={"kind": "image", "file": (io.BytesIO(body), "r.img")}, content_type="multipart/form-data"
                )
                self.assertEqual(200, response.status_code, response.json)
                self.assertEqual("Rechnung", response.json["text"])

    def test_pages_are_rendered_within_a_pixel_bound(self) -> None:
        calls: list[list[str]] = []

        def fake_run_tool(cmd, timeout, **kwargs):  # noqa: ANN001, ANN003, ANN202
            calls.append(cmd)
            if cmd[0] == "pdftoppm":
                (Path(cmd[-1]).parent / "page-1.ppm").write_bytes(b"P6")
            return subprocess.CompletedProcess(cmd, 0, b"text", b"")

        with patch.object(validator, "_run_tool", side_effect=fake_run_tool):
            response = self.client.post(
                "/ocr", data={"kind": "pdf", "file": (io.BytesIO(b"%PDF-1.7\n"), "scan.pdf")}, content_type="multipart/form-data"
            )

        self.assertEqual(200, response.status_code)
        render = calls[0]
        self.assertEqual(str(validator.OCR_RENDER_LONG_SIDE), render[render.index("-scale-to") + 1])
        self.assertEqual(str(validator.OCR_MAX_PAGES), render[render.index("-l") + 1])

    def test_directories_of_a_killed_worker_are_swept(self) -> None:
        stale = [self.root / "request-old", self.root / "ocr-old", self.root / "kosit-old"]
        fresh = self.root / "request-new"
        foreign = self.root / "keep-me"
        for path in stale + [fresh, foreign]:
            path.mkdir()
            (path / "invoice.xml").write_bytes(b"<Invoice/>")
        old = time.time() - validator.STALE_TEMP_SECONDS - 60
        for path in stale + [foreign]:
            os.utime(path, (old, old))

        removed = validator._sweep_stale_temp()

        self.assertEqual(3, removed)
        self.assertEqual(sorted(["request-new", "keep-me"]), sorted(p.name for p in self.root.iterdir()))


class OcrErrorTest(ServiceTestCase):
    """B13: OCR faults answer JSON without process output, and the next call works."""

    def _ocr(self, kind: str = "image"):  # noqa: ANN202
        body = (io.BytesIO(png(20, 20)), "r.png") if kind == "image" else (io.BytesIO(b"%PDF-1.7\n"), "scan.pdf")
        return self.client.post("/ocr", data={"kind": kind, "file": body}, content_type="multipart/form-data")

    def test_missing_binaries_are_a_structured_unavailable_error(self) -> None:
        for kind in ("image", "pdf"):
            with self.subTest(kind), patch.object(validator, "_run_tool", side_effect=FileNotFoundError(2, "No such file", "tesseract")):
                response = self._ocr(kind)
            self.assertEqual(503, response.status_code)
            self.assertTrue(response.is_json)
            self.assertEqual("ocr_unavailable", response.json["error"])
        self.assertEqual([], list(self.root.iterdir()))

    def test_tool_failures_do_not_leak_process_output(self) -> None:
        failing = subprocess.CompletedProcess([], 1, b"", b"Error in pixRead: file /tmp/ocr-x/Rechnung-Kunde-Mueller.png CUSTOMER-SECRET")
        with patch.object(validator, "_run_tool", return_value=failing):
            response = self._ocr()
        self.assertEqual(422, response.status_code)
        self.assertEqual("ocr_failed", response.json["error"])
        self.assertNotIn("CUSTOMER-SECRET", response.get_data(as_text=True))
        self.assertNotIn("Mueller", response.get_data(as_text=True))

    def test_a_storage_fault_while_saving_is_json(self) -> None:
        with patch("werkzeug.datastructures.FileStorage.save", side_effect=OSError(28, "No space left on device")):
            response = self._ocr()
        self.assertEqual(507, response.status_code)
        self.assertEqual("storage_error", response.json["error"])

    def test_the_next_request_succeeds_after_a_fault(self) -> None:
        with patch.object(validator, "_run_tool", side_effect=FileNotFoundError(2, "No such file", "tesseract")):
            self._ocr()
        with patch.object(validator, "_run_tool", return_value=subprocess.CompletedProcess([], 0, b"ok", b"")):
            response = self._ocr()
        self.assertEqual(200, response.status_code)

    def test_health_names_ocr_readiness_separately(self) -> None:
        self._tools_present()
        validator.SCENARIOS_PEPPOL.parent.mkdir(parents=True, exist_ok=True)
        validator.SCENARIOS_PEPPOL.write_bytes(b"x")
        with patch.object(validator.shutil, "which", side_effect=lambda name: None if name in {"tesseract", "pdftoppm"} else "/usr/bin/" + name):
            payload = validator._health_payload()
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["ocr_ready"])

    def test_unauthorized_ocr_is_401_json(self) -> None:
        validator.TOKEN = "s3cret"
        try:
            response = self._ocr()
        finally:
            validator.TOKEN = ""
        self.assertEqual(401, response.status_code)
        self.assertEqual("unauthorized", response.json["error"])


if __name__ == "__main__":
    unittest.main()
