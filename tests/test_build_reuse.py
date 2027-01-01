"""One build serving several deployments of a commit, using private temporary files only."""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from lib import setup_common
from lib.builds import reuse, setup as build_setup, setup_retention, setup_sources
from lib.builds.artifacts import create_artifact, unpack_artifact
from lib.builds.delivery import BuildDeliveryController, DeliveryPlan, DeliveryRecoveryRequired
from lib.builds.protocol import encode_document, request_digest
from lib.builds.reuse import BuildCache, FinishedBuild, reuse_key
from lib.builds.selection import BuilderSelection, SSHEndpoint
from lib.builds.setup_retention import KEPT_SECONDS, prune_build_cache
from lib.builds.source import unpack_source_snapshot
from lib.config import SetupConfig
from lib.operation_state import OperationStateStore
from tests.test_build_delivery import BuildDeliveryFixture
from tests.test_build_protocol import build_request
from tests.test_build_setup_plan import capabilities, enrollment


KEY = "1" * 64 + "-" + "2" * 64
RETAGGED = "1" * 64 + "-" + "3" * 64


def allow_small_disk(test: unittest.TestCase) -> None:
    """Test filesystems are smaller than the space the cache leaves free."""
    for module in (reuse, setup_retention):
        patcher = patch.object(module, "BUILD_CACHE_FREE_BYTES", 0)
        patcher.start()
        test.addCleanup(patcher.stop)


class ReuseKeyTests(unittest.TestCase):
    def key(self, request=None, **changes):
        options = {"policy": "same-tags", "tags_sha256": "4" * 64, "builder": "builds.example",
                   "tools": {"node": "v24.1.0"}} | changes
        return reuse_key(request or build_request(), **options)

    def test_destination_attempt_limits_and_clone_packing_do_not_matter(self):
        other = build_request()
        other.update(request_id="9" * 32, project="production")
        other["source"]["snapshot_sha256"] = "8" * 64
        other["limits"]["timeout_seconds"] = 60
        self.assertEqual(self.key(other), self.key())
        self.assertEqual(self.key(builder="BUILDS.example."), self.key())

    def test_every_build_input_separates_builds(self):
        keys = {self.key(), self.key(tags_sha256="5" * 64), self.key(builder="other.example"),
                self.key(tools={"node": "v24.2.0"})}
        for change in (
            lambda request: request["source"].update(revision="7" * 40),
            lambda request: request["source"].update(manifest_sha256="7" * 64),
            lambda request: request["platform"].update(baseline="debian-14"),
            lambda request: request["components"][0]["commands"].append("echo extra"),
            lambda request: request["components"][0]["env"].update(MODE="other"),
            lambda request: request["components"][0]["artifacts"].append("other"),
        ):
            request = build_request()
            change(request)
            keys.add(self.key(request))
        self.assertEqual(len(keys), 10)

    def test_manifest_policy_controls_tags_and_opt_out(self):
        self.assertEqual(self.key(policy="ignore-tags"), self.key(policy="ignore-tags", tags_sha256="5" * 64))
        self.assertIsNone(self.key(policy="never"))
        self.assertIsNone(self.key(tags_sha256=None))
        self.assertIsNone(self.key(builder=None))


class BuildCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        allow_small_disk(self)
        self.cache = BuildCache(str(self.workspace))

    def keep(self, key=KEY, content=b"bundle bytes", age=0.0):
        source = self.workspace / "deployed.bundle"
        source.write_bytes(content)
        source.chmod(0o600)
        build = FinishedBuild(str(source), hashlib.sha256(content).hexdigest(), len(content), "b" * 32, "stage.example.com")
        self.assertTrue(self.cache.keep(key, build))
        bundle = Path(self.cache.root) / (key + ".bundle")
        stamp = bundle.stat().st_mtime - age
        os.utime(bundle, (stamp, stamp))
        return bundle

    def names(self):
        return {path.name for path in Path(self.cache.root).iterdir()}

    def test_kept_build_is_private_and_found_until_it_expires(self):
        self.assertIsNone(self.cache.find(KEY))
        bundle = self.keep()
        found = self.cache.find(KEY)
        self.assertEqual((found.path, found.size, found.site), (str(bundle), 12, "stage.example.com"))
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(self.cache.root).stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.names(), {KEY + ".bundle", KEY + ".json"})
        self.keep(age=KEPT_SECONDS + 1)
        self.assertIsNone(self.cache.find(KEY))

    def test_unusable_entries_are_a_miss(self):
        for damage in ("size", "mode", "link", "record", "record_mode", "directory"):
            with self.subTest(damage=damage):
                bundle = self.keep()
                if damage == "size":
                    bundle.write_bytes(b"short")
                elif damage == "mode":
                    bundle.chmod(0o644)
                elif damage == "link":
                    bundle.rename(bundle.with_name("moved"))
                    bundle.symlink_to("moved")
                elif damage == "record":
                    bundle.with_suffix(".json").write_text('{"schema": 1}')
                elif damage == "record_mode":
                    bundle.with_suffix(".json").chmod(0o644)
                else:
                    Path(self.cache.root).chmod(0o755)
                self.assertIsNone(self.cache.find(KEY))
                Path(self.cache.root).chmod(0o700)
                self.cache.discard(KEY)

    def test_failed_reader_does_not_remove_a_newer_build(self):
        self.keep()
        original = self.cache.find(KEY)
        self.keep(content=b"other bundle")
        self.cache.discard(KEY, expected=original)
        self.assertNotEqual(self.cache.find(KEY).sha256, original.sha256)
        with self.assertRaises(ValueError):
            self.cache.discard("../unrelated")

    def test_publication_counts_allocated_blocks_and_records(self):
        self.keep()
        used = sum(path.stat().st_blocks * 512 for path in Path(self.cache.root).iterdir())
        with patch.object(setup_retention, "BUILD_CACHE_BYTES", used + 1):
            self.keep(RETAGGED)
        self.assertIsNone(self.cache.find(KEY))
        self.assertIsNotNone(self.cache.find(RETAGGED))

    def test_tag_difference_is_reported_only_for_a_usable_build(self):
        self.assertFalse(self.cache.differs_only_in_tags(RETAGGED))
        self.keep()
        self.assertTrue(self.cache.differs_only_in_tags(RETAGGED))
        self.assertFalse(self.cache.differs_only_in_tags(KEY))
        self.assertFalse(self.cache.differs_only_in_tags("6" * 64 + "-" + "2" * 64))
        self.keep(age=KEPT_SECONDS + 1)
        self.assertFalse(self.cache.differs_only_in_tags(RETAGGED))

    def test_pruning_removes_expired_and_half_written_entries(self):
        self.assertEqual(prune_build_cache(str(self.workspace), apply=True), 0)
        self.keep(RETAGGED)
        expired = self.keep(age=KEPT_SECONDS + 1)
        root = Path(self.cache.root)
        for name in ("7" * 64 + "-" + "7" * 64 + ".bundle", ".partial-old", ".partial-new", "unrelated"):
            (root / name).write_bytes(b"x")
        os.utime(root / ".partial-old", (1, 1))
        before = self.names()
        self.assertGreater(prune_build_cache(str(self.workspace), apply=False), 0)
        self.assertEqual(self.names(), before)
        prune_build_cache(str(self.workspace), apply=True)
        self.assertFalse(expired.exists())
        self.assertEqual(self.names(), {RETAGGED + ".bundle", RETAGGED + ".json", ".partial-new", "unrelated"})
        # Another setup can drop its partial copy while this one lists the directory.
        with patch.object(setup_retention.os, "listdir", return_value=[".partial-gone", *self.names()]):
            self.assertEqual(prune_build_cache(str(self.workspace), apply=True), 0)

    def test_space_limits_drop_the_oldest_build_first(self):
        oldest = self.keep(content=b"x" * 8192, age=100)
        newest = self.keep(RETAGGED, content=b"y" * 8192)
        used = sum(path.stat().st_blocks * 512 for path in Path(self.cache.root).iterdir())
        with patch.object(setup_retention, "BUILD_CACHE_BYTES", used - 1):
            prune_build_cache(str(self.workspace), apply=True)
        self.assertFalse(oldest.exists())
        self.assertTrue(newest.exists())
        with patch.object(setup_retention, "BUILD_CACHE_FREE_BYTES", 2**62):
            prune_build_cache(str(self.workspace), apply=True)
        self.assertEqual(self.names(), set())

    def test_a_full_disk_skips_the_cache_without_leaving_files(self):
        source = self.workspace / "deployed.bundle"
        source.write_bytes(b"content")
        source.chmod(0o600)
        build = FinishedBuild(str(source), "a" * 64, 7, "b" * 32, "stage.example.com")
        with patch.object(reuse, "BUILD_CACHE_FREE_BYTES", 2**62):
            self.assertFalse(self.cache.keep(KEY, build))
        self.assertEqual(self.names(), set())


class DeliveryReuseTests(BuildDeliveryFixture, unittest.TestCase):
    """The fixture's sources model separate clones: one commit, two snapshot digests."""

    def setUp(self):
        super().setUp()
        allow_small_disk(self)
        self.cache = BuildCache(str(self.root))
        self.controller.cache = self.cache
        self.messages = []
        self.controller.progress = self.messages.append
        # The second fixture application is a service, which needs its own build.
        self.select(self.plans[0], self.plan(3))

    def select(self, *plans: DeliveryPlan, key: str = KEY) -> None:
        self.plans = [replace(plan, reuse_key=key) for plan in plans]
        self.by_request |= {plan.request["request_id"]: plan for plan in self.plans}
        self.by_app |= {plan.deployment["application"]: plan for plan in self.plans}
        self.artifacts |= {plan.request["request_id"]: self.bundle(plan) for plan in self.plans}

    def fill_cache(self) -> Path:
        """Deliver to one host, then keep its bundle as a successful setup does."""
        first = self.plans[:1]
        self.plans, remaining = first, self.plans[1:]
        receipt = self.controller.deliver(first)
        item = receipt.applications[0]
        path = self.workspace / f"artifact-{item.request_id}.bundle"
        self.assertTrue(self.cache.keep(KEY, FinishedBuild(
            str(path), item.artifact_sha256, item.artifact_size, item.request_id, "app1.example")))
        self.next_host(remaining)
        return Path(self.cache.root) / (KEY + ".bundle")

    def next_host(self, plans) -> None:
        self.plans = list(plans)
        self.workspace = self.root / f"delivery-{len(list(self.root.iterdir()))}"
        self.workspace.mkdir(mode=0o700)
        self.admissions.clear()
        for mock in (self.builder.submit, self.builder.download_artifact, self.target.stage, self.target.status):
            mock.reset_mock()
        self.controller.workspace = str(self.workspace)
        self.controller.journal_path = str(self.workspace / "delivery.json")

    def assert_staged_for(self, plan: DeliveryPlan, call) -> None:
        """Run the target's own bundle check against the production request."""
        fields = call.kwargs
        self.assertEqual(fields["request"], plan.request)
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            descriptor = unpack_artifact(fields["artifact_path"], plan.request, temporary + "/release",
                                         expected_sha256=fields["artifact_sha256"])
            self.assertEqual(Path(temporary, "release/index.html").read_bytes(), b"verified built bytes")
        self.assertEqual(descriptor["request_sha256"], request_digest(plan.request))

    def test_destinations_in_one_deployment_share_the_first_build(self):
        receipt = self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()
        self.builder.download_artifact.assert_called_once()
        self.assert_staged_for(self.plans[1], self.target.stage.call_args)
        self.assertEqual([item.reused_from for item in receipt.applications],
                         [None, self.plans[0].request["request_id"]])
        self.assertNotEqual(receipt.applications[0].artifact_sha256, receipt.applications[1].artifact_sha256)

    def test_production_reuses_the_cached_stage_build_without_the_builder_queue(self):
        self.fill_cache()
        receipt = self.controller.deliver(self.plans)
        self.builder.submit.assert_not_called()
        self.builder.download_artifact.assert_not_called()
        self.assert_staged_for(self.plans[0], self.target.stage.call_args)
        self.target.activate.assert_called()
        self.assertEqual(receipt.applications[0].reused_from, "0" * 31 + "1")
        self.assertTrue(any("Reusing the build from app1.example" in message for message in self.messages))

    def test_changed_bundle_is_forgotten_and_built_again(self):
        bundle = self.fill_cache()
        content = bytearray(bundle.read_bytes())
        content[-1] ^= 1
        bundle.write_bytes(content)
        receipt = self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()
        self.assertIsNone(receipt.applications[0].reused_from)
        self.assertFalse(bundle.exists())

    def test_build_of_another_commit_is_refused_even_under_a_matching_key(self):
        self.fill_cache()
        plan = self.plans[0]
        request = deepcopy(plan.request)
        request["source"]["revision"] = "d" * 40
        self.select(replace(plan, request=request))
        self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()

    def test_cache_cleanup_failure_does_not_prevent_a_fresh_build(self):
        bundle = self.fill_cache()
        bundle.write_bytes(b"x" * bundle.stat().st_size)
        with patch.object(self.cache, "discard", side_effect=PermissionError):
            receipt = self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()
        self.assertIsNone(receipt.applications[0].reused_from)

    def test_new_tag_builds_again_and_names_the_setting(self):
        self.fill_cache()
        self.select(*self.plans, key=RETAGGED)
        self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()
        self.assertTrue(any('"build_reuse": "ignore-tags"' in message for message in self.messages))

    def test_rebuild_skips_the_cache_and_still_shares_within_the_deployment(self):
        self.fill_cache()
        self.select(self.plan(4), self.plan(5))
        self.controller.cache = None
        self.controller.deliver(self.plans)
        self.builder.submit.assert_called_once()
        self.assertEqual(self.target.stage.call_count, 2)

    def interrupted(self) -> DeliveryRecoveryRequired:
        with self.assertRaises(DeliveryRecoveryRequired) as caught:
            self.controller.deliver(self.plans)
        self.assertTrue(caught.exception.staging_retryable)
        return caught.exception

    def resume(self):
        marker = OperationStateStore(self.controller.journal_path).load()
        receipt = self.controller.deliver(self.plans, resume=marker)
        self.builder.submit.assert_not_called()
        self.builder.status.assert_not_called()
        self.assertEqual(receipt.applications[0].reused_from, "0" * 31 + "1")

    def test_interrupted_copy_starts_over_on_resume(self):
        self.fill_cache()
        with patch("lib.builds.delivery.unpack_artifact", side_effect=KeyboardInterrupt):
            self.interrupted()
        self.assertEqual(self.entries()[0]["status"], "reserved")
        self.assertTrue(list(self.workspace.glob("artifact-*.bundle")))
        self.resume()

    def test_interrupted_stage_resumes_the_same_copy(self):
        self.fill_cache()
        self.target.stage.side_effect = KeyboardInterrupt
        self.interrupted()
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["reused_from"]), ("staging", "0" * 31 + "1"))
        self.target.stage.side_effect = self.stage
        with patch("lib.builds.delivery.readdress_artifact", side_effect=AssertionError("Copied twice")):
            self.resume()
        self.assertEqual(self.target.stage.call_args.kwargs["artifact_sha256"], entry["artifact_sha256"])


def git(directory: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Example", "-c", "user.email=dev@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", *arguments],
        cwd=directory, check=True, capture_output=True,
        env={"PATH": os.defpath, "HOME": str(directory), "GIT_CONFIG_NOSYSTEM": "1"},
    )


class StageThenProductionTests(unittest.TestCase):
    """Real clones, snapshots, planning, delivery and verification; only hosts are simulated."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        allow_small_disk(self)
        self.repository = self.root / "origin"
        self.repository.mkdir()
        self.policy = None
        git(self.repository, "init", "-q", "-b", "main")
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.builds = []
        self.releases = {}
        self.output = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        endpoint = SSHEndpoint("unused.example", "bw-fixed", "/private/key", "/private/known_hosts", "alice")
        builder = SetupConfig(host="builder.example", username="agent", system_type="server_lite")
        for name, value in (
            ("resolve_saved_builder", Mock(return_value=BuilderSelection(builder, endpoint))),
            ("resolve_target_endpoint", Mock(return_value=endpoint)),
            ("_preflight_target", Mock()), ("preflight_conversion_routes", Mock()),
            ("preflight_delivery_storage", Mock(return_value={})), ("_check_workspace_capacity", Mock()),
            ("get_workspace_dir", Mock(return_value=str(self.workspace))),
            ("_prepare_sources", self.prepare), ("strict_ssh_transport", lambda *_a, **_k: ExitStack()),
            ("reuse_strict_root_connection", lambda *_a, **_k: ExitStack()),
            ("BuildHostClient", Mock()), ("BuildTargetClient", Mock()),
            ("BuildDeliveryController", self.controller),
        ):
            stack.enter_context(patch.object(build_setup, name, value))
        for client in (build_setup.BuildHostClient, build_setup.BuildTargetClient):
            client.return_value = Mock(__enter__=lambda mock: mock, __exit__=lambda *_args: None)
        build_setup.BuildHostClient.return_value.capabilities.return_value = capabilities()
        stack.enter_context(patch("lib.builds.delivery._check_workspace_capacity"))
        stack.enter_context(patch("sys.stdout", self.output))

    def commit(self, text: str, **fields) -> None:
        manifest = {"version": 1, "build_runtimes": ["go"], "components": [
            {"name": "web", "type": "static", "domain": "{{domain}}", "output": "dist", "build": "make site"},
        ]} | fields
        (self.repository / "basaltwater.json").write_text(json.dumps(manifest))
        (self.repository / "page.txt").write_text(text)
        git(self.repository, "add", "-A")
        git(self.repository, "commit", "-q", "-m", text)

    def prepare(self, specs, destination):
        """Clone as the controller does, replacing only the HTTPS fetch."""
        def runner(command, *, cwd, env, input_data, timeout, max_output_bytes, file_size_limit=None):
            command = [str(self.repository) if item.startswith("https://") else item for item in command]
            command = ["protocol.allow=always" if item == "protocol.allow=never" else item for item in command]
            result = subprocess.run(command, cwd=cwd, env=dict(env), input=input_data, capture_output=True, check=True)
            return result.stdout if max_output_bytes else b""

        with patch.object(setup_sources.shutil, "disk_usage", return_value=Mock(free=2**50)):
            return setup_sources.prepare_setup_sources(specs, destination, runner=runner)

    def controller(self, **options):
        delivery = BuildDeliveryController(**options)
        bundles = {}

        def submit(request, source):
            self.builds.append(request["request_id"])
            work = self.root / f"build-{len(self.builds)}"
            checkout, _ = unpack_source_snapshot(source, str(work), expected_source=request["source"])
            dist = Path(checkout) / "dist"
            dist.mkdir()
            # Builds need not be reproducible, which makes reuse worth checking.
            dist.joinpath("index.html").write_bytes(Path(checkout, "page.txt").read_bytes() + os.urandom(8))
            path = str(self.workspace / (request["request_id"] + ".bundle"))
            bundles[request["request_id"]] = path
            built = create_artifact(checkout, request, path, toolchains={"go": "go1.26.2"})
            return {"state": "succeeded", "cancel_requested": False, "artifact": {
                "sha256": built["sha256"], "size": built["size"], "request_sha256": request_digest(request),
                "descriptor_sha256": hashlib.sha256(encode_document(built["descriptor"])).hexdigest()}}

        def download(request_id, path, _digest, _size):
            Path(path).write_bytes(Path(bundles[request_id]).read_bytes())
            Path(path).chmod(0o600)

        def invoke_target(method, **fields):
            operation = {"operation_id": "f" * 32, "generation": 1}
            if method == "stage":
                release = self.root / f"release-{len(list(self.root.iterdir()))}"
                release.mkdir(mode=0o700)
                unpack_artifact(fields["artifact_path"], fields["request"], str(release / "tree"),
                                expected_sha256=fields["artifact_sha256"])
                domain = fields["deployment"]["components"][0]["domain"]
                self.releases[domain] = (release / "tree/dist/index.html").read_bytes()
                return {**operation, "artifact_sha256": fields["artifact_sha256"],
                        "artifact_size": fields["artifact_size"], "status": "staged"}
            return {**operation, "artifact_sha256": fields["artifact_sha256"], "status": "completed",
                    "application": fields["deployment"]["application"]}

        builder, target = options["builder"], options["target"]
        builder.timeout = 300
        target.timeout = 300
        builder.submit.side_effect = submit
        builder.download_artifact.side_effect = download
        target.reserve.side_effect = lambda **_fields: {
            "operation_id": "f" * 32, "generation": 1, "bindings_sha256": "c" * 64}
        target.stage.side_effect = lambda **fields: invoke_target("stage", **fields)
        target.activate.side_effect = lambda **fields: invoke_target("activate", **fields)
        target.status.return_value = {"expired": False}
        # Admission documents have their own tests; here they are always current.
        delivery._preflight = Mock()
        delivery._current = Mock()
        return delivery

    def config(self, domain: str, ref: str = "", *, dry_run: bool = False) -> SetupConfig:
        policy = enrollment()
        policy["policy"]["applications"]["site"]["components"] = {
            "web": {"type": "static", "domain": domain, "path": "/"}}
        return SetupConfig(
            host="host-" + domain, username="agent", system_type="server_web", machine_type="vm", build_on="builder",
            build_target_enrollment=policy, deploy_specs=[[domain, "https://example.com/site.git" + ref]],
            ssh_key="/private/key", ssh_access_sources=["192.0.2.10/32"],
            dry_run=dry_run,
        )

    def deploy(self, domain: str, ref: str = "", **options) -> bytes:
        config = self.config(domain, ref, dry_run=options.pop("dry_run", False))
        with patch("lib.builds.delivery._validate_job_record", side_effect=lambda job, *_args: job):
            self.assertEqual(build_setup.run_build_setup(config, apply_setup=Mock(return_value=0), **options), 0)
        return self.releases.get(domain, b"")

    def test_production_gets_the_files_that_stage_ran(self):
        self.commit("first")
        stage = self.deploy("stage.example.com")
        self.deploy("www.example.com", dry_run=True)
        self.assertRegex(self.output.getvalue(), r"Reuse the build of [0-9a-f]{40} from stage\.example\.com")
        self.assertEqual(self.deploy("www.example.com"), stage)
        self.assertEqual(len(self.builds), 1)
        self.commit("second")
        self.assertNotEqual(self.deploy("www.example.com"), stage)
        self.assertEqual(len(self.builds), 2)

    def test_tag_before_stage_reuses_by_default(self):
        self.commit("release")
        git(self.repository, "tag", "v1")
        stage = self.deploy("stage.example.com", "#tag=v1")
        self.assertEqual(self.deploy("www.example.com", "#tag=v1"), stage)
        self.assertEqual(len(self.builds), 1)

    def test_tool_change_between_planning_and_delivery_forces_a_build(self):
        self.commit("first")
        stage = self.deploy("stage.example.com")
        changed = capabilities()
        changed["tool_versions"]["go"] = "go1.26.3"
        build_setup.BuildHostClient.return_value.capabilities.side_effect = [capabilities(), changed]
        self.assertNotEqual(self.deploy("www.example.com"), stage)
        self.assertEqual(len(self.builds), 2)

    def test_interrupted_rebuild_still_skips_cache_on_retry(self):
        self.commit("first")
        stage = self.deploy("stage.example.com")
        with patch.object(BuildDeliveryController, "_copy_finished_build", side_effect=KeyboardInterrupt), \
             self.assertRaises(build_setup.BuildSetupRecoveryRequired):
            self.deploy("www.example.com", rebuild=True)
        rebuilt = self.deploy("www.example.com", retry_delivery=True)
        self.assertNotEqual(rebuilt, stage)
        self.assertEqual(self.deploy("stage.example.com"), rebuilt)
        self.assertEqual(len(self.builds), 2)

    def test_saved_deploy_requires_explicit_retry_to_resume_interrupted_reuse(self):
        import basaltwater

        self.commit("first")
        stage = self.deploy("stage.example.com")
        domain = "www.example.com"
        config = self.config(domain)
        saved = {"host": config.host, "system_type": config.system_type, "args": config.to_dict()}
        with patch.dict(os.environ, BASALTWATER_WORKSPACE=str(self.workspace)), \
             patch.object(basaltwater, "_batch_configs", return_value=[saved]), \
             patch.object(basaltwater, "save_setup_command"), \
             patch.object(setup_common, "_run_remote_setup_locked", return_value=0) as apply:
            def run(*flags):
                args = basaltwater.parse_deploy_command_args([config.host, "--yes", *flags])
                return basaltwater.run_deploy_command(args)

            with patch.object(BuildDeliveryController, "_copy_finished_build", side_effect=KeyboardInterrupt):
                self.assertEqual(run(), 1)
            self.assertIn("staging_interrupted", self.output.getvalue())
            apply.reset_mock()  # Initial enrollment ran before the copy started.
            self.assertEqual(run(), 1)
            apply.assert_not_called()
            with patch.object(basaltwater, "store_cli_credentials") as credentials:
                self.assertEqual(run("--retry-build-setup"), 0, self.output.getvalue())
                credentials.assert_not_called()
            apply.assert_called_once()
        self.assertEqual(self.releases[domain], stage)
        self.assertEqual(len(self.builds), 1)

    def test_tag_after_stage_reuses_when_the_build_ignores_tags(self):
        for policy, builds in (("ignore-tags", 1), ("same-tags", 2)):
            with self.subTest(policy=policy):
                before = len(self.builds)
                self.commit(policy, build_reuse=policy)
                stage = self.deploy("stage.example.com", "#branch=main")
                git(self.repository, "tag", "release-" + policy)
                production = self.deploy("www.example.com", "#tag=release-" + policy)
                self.assertEqual(len(self.builds) - before, builds)
                self.assertEqual(production == stage, builds == 1)

    def test_rebuild_and_opt_out_always_build(self):
        self.commit("first")
        stage = self.deploy("stage.example.com")
        rebuilt = self.deploy("www.example.com", rebuild=True)
        self.assertNotEqual(rebuilt, stage)
        # The newer build replaces the cached one.
        self.assertEqual(self.deploy("stage.example.com"), rebuilt)
        self.assertEqual(len(self.builds), 2)
        self.commit("changing content", build_reuse="never")
        self.deploy("stage.example.com")
        self.deploy("www.example.com")
        self.assertEqual(len(self.builds), 4)

    def test_failed_setup_is_not_cached(self):
        self.commit("first")
        with patch.object(build_setup, "record_setup_success", side_effect=OSError("no receipt")), \
             self.assertRaises(build_setup.BuildSetupRecoveryRequired):
            self.deploy("stage.example.com")
        self.deploy("www.example.com")
        self.assertEqual(len(self.builds), 2)

    def test_cache_problems_never_fail_a_finished_setup(self):
        self.commit("first")
        cache = self.workspace / "build-cache"
        cache.mkdir(mode=0o755)
        cache.chmod(0o755)
        self.deploy("stage.example.com")
        self.assertIn("was not kept for reuse", self.output.getvalue())
        self.assertEqual(list(cache.iterdir()), [])

    def test_rebuild_needs_a_selected_builder(self):
        config = SetupConfig(host="site.example", username="agent", system_type="server_web", machine_type="vm")
        with patch.object(setup_common, "_run_remote_setup_locked", side_effect=AssertionError("Setup started")):
            self.assertEqual(setup_common.run_remote_setup(config, rebuild=True), 1)
        self.assertIn("--build-on", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
