"""Build, launch and CI configuration of the validator service.

- The standalone launcher serves without a token only on a loopback port and
  then switches the container into its explicit development mode; it never
  puts the token on the docker command line.
- Every RUN of the Dockerfile fails the build when one of its commands fails;
  only the documented non-zero exit of `pdftoppm -h` is tolerated.
- The CI test job installs its test dependencies explicitly.
- The production compose file needs a token and bounds memory, processes, CPU
  and temporary disk.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

SERVICE = Path(__file__).parents[1]
REPO = SERVICE.parents[1]
# The service lives in services/validator of its development repository and
# at the root of the public one; the build workflow follows that layout.
FLAT = (SERVICE / ".github" / "workflows" / "build-validator.yml").is_file()
WORKFLOW = (SERVICE if FLAT else REPO) / ".github" / "workflows" / "build-validator.yml"
SERVICE_PREFIX = "" if FLAT else "services/validator/"


class LauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        shutil.copy(SERVICE / "run-standalone.sh", self.root / "run-standalone.sh")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.log = self.root / "docker.log"
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "ARGS $*" >> "$DOCKER_LOG"\n'
            'printf "%s\\n" "TOKEN_ENV ${BWP_VALIDATOR_TOKEN-<unset>}" >> "$DOCKER_LOG"\n'
            "exit 0\n"
        )
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        self.path = f"{bin_dir}:{os.environ['PATH']}"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _up(self, **env: str) -> tuple[subprocess.CompletedProcess[str], str]:
        values = {"PATH": self.path, "DOCKER_LOG": str(self.log), "HOME": str(self.root)}
        values.update(env)
        proc = subprocess.run(["bash", str(self.root / "run-standalone.sh"), "up"], env=values, capture_output=True, text=True, timeout=30)
        log = self.log.read_text() if self.log.exists() else ""
        return proc, log

    @staticmethod
    def _run_line(log: str) -> str:
        lines = [line for line in log.splitlines() if line.startswith("ARGS run ")]
        return lines[0] if lines else ""

    def test_without_a_token_only_loopback_is_published_in_development_mode(self) -> None:
        for host, publish in (("", "127.0.0.1:8080:8080"), ("127.0.0.1", "127.0.0.1:8080:8080"), ("127.0.0.2", "127.0.0.2:8080:8080"), ("::1", "[::1]:8080:8080"), ("[::1]", "[::1]:8080:8080")):
            with self.subTest(host=host):
                self.log.unlink(missing_ok=True)
                proc, log = self._up(**({"BWP_VALIDATOR_HOST": host} if host else {}))
                self.assertEqual(0, proc.returncode, proc.stderr)
                run = self._run_line(log)
                self.assertIn(f"-p {publish}", run)
                self.assertIn("-e BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=1", run)

    def test_without_a_token_a_reachable_binding_is_refused(self) -> None:
        for host in ("0.0.0.0", "::", "192.168.1.20", "203.0.113.7", "127.0.0.1.example.com", "localhost"):
            for token in ("", "   "):
                with self.subTest(host=host, token=repr(token)):
                    self.log.unlink(missing_ok=True)
                    proc, log = self._up(BWP_VALIDATOR_HOST=host, BWP_VALIDATOR_TOKEN=token)
                    self.assertNotEqual(0, proc.returncode)
                    self.assertIn("BWP_VALIDATOR_TOKEN", proc.stderr)
                    self.assertEqual("", self._run_line(log))

    def test_a_token_is_handed_over_through_the_environment(self) -> None:
        proc, log = self._up(BWP_VALIDATOR_HOST="0.0.0.0", BWP_VALIDATOR_TOKEN="s3cret-token")
        self.assertEqual(0, proc.returncode, proc.stderr)
        run = self._run_line(log)
        self.assertIn("-p 0.0.0.0:8080:8080", run)
        self.assertNotIn("s3cret-token", run)
        self.assertIn("-e BWP_VALIDATOR_TOKEN ", run)
        self.assertIn("-e BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=0", run)
        self.assertIn("TOKEN_ENV s3cret-token", log)

    def test_the_container_runs_with_resource_limits(self) -> None:
        proc, log = self._up()
        self.assertEqual(0, proc.returncode, proc.stderr)
        run = self._run_line(log)
        for option in ("--memory ", "--pids-limit ", "--cpus ", "--read-only", "--tmpfs /tmp:", "--tmpfs /home/validator:", "--security-opt no-new-privileges", "--cap-drop ALL"):
            self.assertIn(option, run)


def _run_instructions() -> list[str]:
    """RUN instructions of the Dockerfile as the shell receives them."""
    text = (SERVICE / "Dockerfile").read_text()
    joined = re.sub(r"\\\n", "", text)
    return [line[4:] for line in joined.splitlines() if line.startswith("RUN ")]


class DockerfileTest(unittest.TestCase):
    """B14: a failing command fails its RUN."""

    # Commands of the final RUN, each answering with the exit code its
    # STUB_<NAME> variable names (default 0; pdftoppm -h exits 99).
    STUBS = {"pip3": "0", "java": "0", "groupadd": "0", "useradd": "0", "install": "0", "tesseract": "0", "pdftoppm": "99", "apt-get": "0", "rm": "0"}

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        for relative in ("validationtool.jar", "mustang-cli.jar", "scenarios/xrechnung/scenarios.xml", "scenarios/peppol-bis/scenarios.xml"):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"artifact")
        self.stub_dir = self.root / "stubs"
        self.stub_dir.mkdir()
        for name, code in self.STUBS.items():
            variable = "STUB_" + name.upper().replace("-", "_")
            stub = self.stub_dir / name
            stub.write_text(f'#!/bin/sh\nexit "${{{variable}:-{code}}}"\n')
            stub.chmod(0o755)
        self.verapdf = self.root / "verapdf-installed/bin/verapdf"
        self.verapdf.parent.mkdir(parents=True)
        self._verapdf_exit(0)
        scripts = [run for run in _run_instructions() if "pdftoppm" in run]
        self.assertEqual(1, len(scripts))
        self.script = scripts[0].replace("/opt/validator", str(self.root))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _verapdf_exit(self, code: int) -> None:
        self.verapdf.write_text(f"#!/bin/sh\nexit {code}\n")
        self.verapdf.chmod(0o755)

    def _run(self, **env: str) -> int:
        values = {"PATH": f"{self.stub_dir}:{os.environ['PATH']}"}
        values.update(env)
        return subprocess.run(["sh", "-c", self.script], env=values, capture_output=True, timeout=30).returncode

    def test_the_final_run_passes_with_the_usual_pdftoppm_exit(self) -> None:
        self.assertEqual(0, self._run())
        self.assertEqual(0, self._run(STUB_PDFTOPPM="0"))

    def test_every_failure_fails_the_final_run(self) -> None:
        self.assertNotEqual(0, self._run(STUB_PIP3="1"), "pip3 install failed")
        self.assertNotEqual(0, self._run(STUB_JAVA="1"), "a JAR smoke failed")
        self.assertNotEqual(0, self._run(STUB_PDFTOPPM="127"), "pdftoppm is missing")
        self._verapdf_exit(2)
        self.assertNotEqual(0, self._run(), "veraPDF failed")
        self._verapdf_exit(0)
        (self.root / "mustang-cli.jar").unlink()
        self.assertNotEqual(0, self._run(), "an artifact is missing")

    def test_every_multi_command_run_stops_at_the_first_failure(self) -> None:
        for script in _run_instructions():
            with self.subTest(script=script[:60]):
                if ";" in script or "||" in script:
                    self.assertRegex(script.lstrip(), r"^set -[a-z]*e", "a RUN with ';' or '||' must start with set -e")
                self.assertNotRegex(script, r";\s*test \$\? ", "an exit status must not be tested after the chain")

    def test_every_download_is_verified_before_use(self) -> None:
        # Rule files and tools are code the service runs: each download is
        # checked against a pinned hash or signature in the same RUN.
        for script in _run_instructions():
            if "curl" not in script or " -o " not in script:
                continue
            with self.subTest(script=script[:60]):
                downloads = len(re.findall(r"curl [^;]*-o ", script))
                checks = script.count("sha256sum -c") + script.count("gpg --batch --verify")
                self.assertGreaterEqual(checks, 1, "a download without a pinned check")
                self.assertGreaterEqual(checks + script.count(".asc"), downloads)
        self.assertNotIn("codeload.github.com", (SERVICE / "Dockerfile").read_text(), "a generated archive has no stable checksum")

    def test_the_peppol_rules_are_taken_from_the_pinned_commit_and_tree(self) -> None:
        scripts = [run for run in _run_instructions() if "validator-configuration-bis" in run]
        self.assertEqual(1, len(scripts))
        script = scripts[0]
        self.assertIn("transfer.fsckObjects=true", script)
        self.assertIn('test "$(git -C /tmp/peppol-bis rev-parse FETCH_HEAD)" = "${PEPPOL_BIS_RELEASE}"', script)
        self.assertIn('''test "$(git -C /tmp/peppol-bis rev-parse 'FETCH_HEAD^{tree}')" = "${PEPPOL_BIS_TREE}"''', script)
        text = (SERVICE / "Dockerfile").read_text()
        self.assertRegex(text, r"ARG PEPPOL_BIS_RELEASE=[0-9a-f]{40}\n")
        self.assertRegex(text, r"ARG PEPPOL_BIS_TREE=[0-9a-f]{40}\n")

    def test_the_server_timeout_exceeds_the_job_budget(self) -> None:
        text = (SERVICE / "Dockerfile").read_text()
        cmd = re.search(r'^CMD \[(.*)\]$', text, re.M)
        self.assertIsNotNone(cmd)
        args = json.loads(f"[{cmd.group(1)}]")
        budget = int(re.search(r'BWP_VALIDATOR_JOB_BUDGET_SECONDS="(\d+)"', text).group(1))
        self.assertGreater(int(args[args.index("--timeout") + 1]), budget)


class WorkflowTest(unittest.TestCase):
    """B15: the test job installs pytest itself."""

    def test_the_test_job_installs_its_declared_test_requirements(self) -> None:
        workflow = WORKFLOW.read_text()
        install = re.search(r"- name: Install dependencies\n\s+run: (.+)", workflow)
        self.assertIsNotNone(install)
        self.assertIn(f"-r {SERVICE_PREFIX}requirements-test.txt", install.group(1))
        requirements = (SERVICE / "requirements-test.txt").read_text()
        self.assertIn("-r requirements.txt", requirements)
        self.assertRegex(requirements, r"(?m)^pytest==\d")
        self.assertNotIn("pytest", (SERVICE / "requirements.txt").read_text())


@unittest.skipUnless(shutil.which("docker") and subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0, "docker compose is not available")
class ComposeTest(unittest.TestCase):
    def _config(self, **env: str) -> subprocess.CompletedProcess[str]:
        values = {key: value for key, value in os.environ.items() if not key.startswith("BWP_")}
        values.update(env)
        return subprocess.run(
            ["docker", "compose", "-f", str(SERVICE / "compose.yaml"), "config", "--format", "json"],
            env=values,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_the_production_stack_needs_a_token(self) -> None:
        self.assertNotEqual(0, self._config().returncode)

    def test_the_distributed_environment_template_has_no_shared_secret(self) -> None:
        template = (SERVICE / ".env.example").read_text(encoding="utf-8")
        secret = re.search(r"(?m)^BWP_VALIDATOR_TOKEN=(.*)$", template)
        self.assertIsNotNone(secret)
        self.assertEqual("", secret.group(1).strip())
        values = {key: value for key, value in os.environ.items() if not key.startswith("BWP_")}
        proc = subprocess.run(
            ["docker", "compose", "--env-file", str(SERVICE / ".env.example"),
             "-f", str(SERVICE / "compose.yaml"), "config", "--format", "json"],
            env=values, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("BWP_VALIDATOR_TOKEN", proc.stderr)

    def test_the_validator_is_bounded(self) -> None:
        proc = self._config(BWP_VALIDATOR_TOKEN="test-token-not-real", BWP_VALIDATOR_DOMAIN="validator.invalid")
        self.assertEqual(0, proc.returncode, proc.stderr)
        service = json.loads(proc.stdout)["services"]["validator"]
        self.assertTrue(service.get("mem_limit"))
        self.assertTrue(service.get("pids_limit"))
        self.assertTrue(service.get("cpus"))
        self.assertTrue(any(str(entry).startswith("/tmp:") for entry in service.get("tmpfs", [])))
        self.assertIn("ALL", service.get("cap_drop", []))
        self.assertIn("no-new-privileges:true", service.get("security_opt", []))


if __name__ == "__main__":
    unittest.main()


class ImagePinTest(unittest.TestCase):
    """Every image the service builds on or runs is pinned reproducibly."""

    DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")

    def test_the_base_image_is_pinned_by_digest(self) -> None:
        bases = [
            line.split()[1]
            for line in (SERVICE / "Dockerfile").read_text().splitlines()
            if line.startswith("FROM ")
        ]
        self.assertTrue(bases)
        for base in bases:
            self.assertRegex(base, self.DIGEST, base)

    def test_compose_follows_the_newest_release_and_pins_everything_else(self) -> None:
        """Updating is "docker compose pull" and "up -d", without a new compose.yaml.

        A fixed version stays possible through BWP_VALIDATOR_IMAGE_TAG.
        """
        images = re.findall(r"^\s*image:\s*(\S+)", (SERVICE / "compose.yaml").read_text(), re.M)
        validator = "ghcr.io/billworkplace/validator:${BWP_VALIDATOR_IMAGE_TAG:-latest}"
        self.assertIn(validator, images)
        for image in images:
            if image != validator:
                self.assertRegex(image, self.DIGEST, image)

    def test_the_version_is_a_plain_number(self) -> None:
        self.assertRegex((SERVICE / "VERSION").read_text().strip(), r"^\d+\.\d+\.\d+$")

    def test_the_workflow_publishes_version_and_commit_tags(self) -> None:
        workflow = WORKFLOW.read_text()
        self.assertIn(":${{ steps.version.outputs.version }}", workflow)
        self.assertIn(":sha-${{ steps.version.outputs.sha }}", workflow)
        self.assertIn("${{ env.IMAGE_NAME }}:latest", workflow)
        self.assertIn("Refuse to overwrite a published version", workflow)

    def test_a_published_image_names_its_version_and_revision(self) -> None:
        workflow = WORKFLOW.read_text()
        self.assertIn("IMAGE_VERSION=${{ steps.version.outputs.version }}", workflow)
        self.assertIn("IMAGE_REVISION=${{ github.sha }}", workflow)
        dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('org.opencontainers.image.version="${IMAGE_VERSION}"', dockerfile)
        self.assertIn('org.opencontainers.image.revision="${IMAGE_REVISION}"', dockerfile)
        self.assertIn("COPY VERSION /opt/validator/VERSION", dockerfile)


class LicenseNoticeTest(unittest.TestCase):
    """The image retains the notices of its pinned tools and rule sets."""

    def test_original_notices_follow_the_pinned_tool_versions(self) -> None:
        dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
        notice = (SERVICE / "NOTICE").read_text(encoding="utf-8")
        for argument, pattern in (
            ("KOSIT_VERSION", "NOTICE-KoSIT-{}.txt"),
            ("XRECHNUNG_RELEASE", "NOTICE-XRechnung-{}.txt"),
            ("MUSTANG_VERSION", "LICENSE-Mustang-{}.txt"),
        ):
            version = re.search(rf"(?m)^ARG {argument}=(\S+)$", dockerfile)
            self.assertIsNotNone(version, argument)
            filename = pattern.format(version.group(1))
            self.assertIn(filename, notice)
            self.assertGreater((SERVICE / "licenses" / filename).stat().st_size, 80)

    def test_the_source_list_follows_the_pinned_versions(self) -> None:
        dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
        sources = (SERVICE / "SOURCES.md").read_text(encoding="utf-8")
        for argument in ("KOSIT_VERSION", "XRECHNUNG_RELEASE", "XRECHNUNG_VERSION", "MUSTANG_VERSION", "VERAPDF_VERSION", "PEPPOL_BIS_RELEASE"):
            version = re.search(rf"(?m)^ARG {argument}=(\S+)$", dockerfile)
            self.assertIsNotNone(version, argument)
            self.assertIn(version.group(1), sources, argument)
        base = re.search(r"(?m)^FROM eclipse-temurin:(\d+(?:\.\d+)*)_(\d+)-", dockerfile)
        self.assertIsNotNone(base)
        self.assertIn(f"jdk-{base.group(1)}+{base.group(2)}", sources)

    def test_the_image_carries_its_licence_source_list_and_package_list(self) -> None:
        dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
        for line in ("COPY LICENSE /opt/validator/LICENSE", "COPY SOURCES.md /opt/validator/SOURCES.md"):
            self.assertIn(line, dockerfile)
        self.assertTrue(any("dpkg-query" in run and "/opt/validator/os-packages.tsv" in run for run in _run_instructions()))
        self.assertEqual((SERVICE / "licenses" / "LICENSE-GPL-3.0.txt").read_bytes(), (SERVICE / "LICENSE").read_bytes())

    def test_every_notice_license_reference_is_supplied_to_the_image(self) -> None:
        notice = (SERVICE / "NOTICE").read_text(encoding="utf-8")
        # A path may end a sentence; the full stop is not part of the filename.
        filenames = [name.rstrip(".") for name in re.findall(r"/opt/validator/licenses/([A-Za-z0-9_.-]+)", notice)]
        self.assertTrue(filenames)
        for filename in filenames:
            self.assertTrue((SERVICE / "licenses" / filename).is_file(), filename)
        self.assertIn("COPY licenses/ /opt/validator/licenses/", (SERVICE / "Dockerfile").read_text())

    def test_every_licence_file_is_named_in_the_notice_and_the_provenance_list(self) -> None:
        notice = (SERVICE / "NOTICE").read_text(encoding="utf-8")
        provenance = (SERVICE / "licenses" / "README.md").read_text(encoding="utf-8")
        for path in sorted((SERVICE / "licenses").glob("*.txt")):
            self.assertIn(f"/opt/validator/licenses/{path.name}", notice, path.name)
            self.assertIn(f"`{path.name}`", provenance, path.name)

    def test_the_components_inside_the_mustang_jar_are_listed(self) -> None:
        notice = (SERVICE / "NOTICE").read_text(encoding="utf-8")
        sources = (SERVICE / "SOURCES.md").read_text(encoding="utf-8")
        for component in ("Saxon-HE", "Rhino", "veraPDF libraries", "logback", "Janino", "dom4j", "StAX Utilities", "SLF4J", "FreeSans", "Source Sans Pro", "Source Serif Pro", "Liberation Sans"):
            self.assertIn(component, notice, component)
            self.assertIn(component, sources, component)
        label = re.search(r'image\.licenses="([^"]+)"', (SERVICE / "Dockerfile").read_text(encoding="utf-8"))
        self.assertIsNotNone(label)
        for licence in ("GPL-3.0-or-later", "MPL-2.0", "EPL-2.0", "EDL-1.0", "OFL-1.1", "BSD-3-Clause", "MIT", "Apache-2.0"):
            self.assertIn(licence, label.group(1))

    def test_copyleft_texts_and_classpath_exception_remain_distinct(self) -> None:
        texts = {
            filename: (SERVICE / "licenses" / filename).read_text(encoding="utf-8")
            for filename in (
                "LICENSE-MPL-2.0.txt", "LICENSE-EUPL-1.2.txt", "LICENSE-GPL-2.0.txt",
                "LICENSE-GPL-2.0-with-classpath-exception.txt", "LICENSE-EDL-1.0.txt",
            )
        }
        self.assertIn("Mozilla Public License Version 2.0", texts["LICENSE-MPL-2.0.txt"])
        self.assertIn("EUROPEAN UNION PUBLIC LICENCE v. 1.2", texts["LICENSE-EUPL-1.2.txt"])
        self.assertIn("Classpath", texts["LICENSE-GPL-2.0-with-classpath-exception.txt"])
        self.assertNotIn("Classpath", texts["LICENSE-GPL-2.0.txt"])
        self.assertIn("Oracle", texts["LICENSE-EDL-1.0.txt"])


class ProxyAllowlistTest(unittest.TestCase):
    """Caddy forwards exactly the routes the service has, nothing else."""

    @staticmethod
    def _site_block(text: str) -> list[str]:
        lines = [line.strip() for line in text.splitlines()]
        start = next(i for i, line in enumerate(lines) if line.startswith("{$"))
        return [line for line in lines[start:] if line]

    def test_the_inline_config_of_compose_matches_the_caddyfile(self) -> None:
        compose = (SERVICE / "compose.yaml").read_text()
        inline = compose.split("    content: |\n", 1)[1].split("\nnetworks:", 1)[0]
        caddyfile = (SERVICE / "Caddyfile").read_text()
        # `$$` keeps Compose from substituting Caddy's own placeholder.
        self.assertEqual(self._site_block(caddyfile), self._site_block(inline.replace("$$", "$")))

    def test_only_the_routes_of_the_service_are_forwarded(self) -> None:
        caddyfile = (SERVICE / "Caddyfile").read_text()
        forwarded = set()
        for line in caddyfile.splitlines():
            line = line.strip()
            if line.startswith("path "):
                forwarded.update(line.split()[1:])
        import importlib.util

        spec = importlib.util.spec_from_file_location("validator_app_routes", SERVICE / "app.py")
        module = importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as temp, unittest.mock.patch.dict(os.environ, {"BWP_VALIDATOR_TEMP_DIR": temp}):
            spec.loader.exec_module(module)
        routes = {rule.rule for rule in module.app.url_map.iter_rules()}
        self.assertEqual(routes, forwarded)
        self.assertIn("respond 404", caddyfile)

    def test_the_validator_has_no_outbound_network(self) -> None:
        compose = (SERVICE / "compose.yaml").read_text()
        network = compose.split("\nnetworks:\n", 1)[1]
        self.assertRegex(network, r"validator-private:\n\s+driver: bridge\n\s+internal: true")

    def test_the_validator_runs_read_only_with_writable_tmpfs_for_its_user(self) -> None:
        compose = (SERVICE / "compose.yaml").read_text()
        validator = compose.split("\n  caddy:\n", 1)[0]
        self.assertRegex(validator, r"(?m)^\s+read_only: true$")
        uid = re.search(r"useradd --uid (\d+) --gid (\d+)", (SERVICE / "Dockerfile").read_text())
        self.assertIsNotNone(uid)
        home = f"/home/validator:rw,nosuid,nodev,size=64m,mode=0700,uid={uid.group(1)},gid={uid.group(2)}"
        self.assertIn(f"- /tmp:rw,nosuid,nodev,", validator)
        self.assertIn(f"- {home}", validator)
        launcher = (SERVICE / "run-standalone.sh").read_text()
        self.assertIn("--read-only", launcher)
        self.assertIn(f'--tmpfs "{home}"', launcher)
