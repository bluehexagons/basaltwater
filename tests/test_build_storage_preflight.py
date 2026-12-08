"""Physical admission is independent from logical storage ceilings."""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.build_enrollment import DEFAULT_POLICY_LIMITS
from lib.build_protocol import MAX_DESCRIPTOR_BYTES
from lib.build_selection import SSHEndpoint
from lib.build_storage_preflight import (
    INODE_RESERVE, RESERVE, SETUP_FREE_MINIMUM, TARGET_RECOVERY, StorageRequest, check_observations,
    preflight_delivery_storage, probe, require_unadmitted_request,
)


class StoragePreflightTests(unittest.TestCase):
    def row(self, path, device=1, free=10**10):
        return dict(path=path, device=device, free_bytes=free, free_inodes=100000,
                    inodes_supported=True, mount="/" if device == 1 else "/tmp")

    def test_same_filesystem_sums_overlapping_allocations_once_with_reserve(self):
        requests = [StorageRequest("/var/lib/store", 100, 10), StorageRequest("/var/www", 200, 20)]
        result = check_observations([self.row(request.path) for request in requests], requests)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["required_bytes"], 300 + RESERVE)
        self.assertEqual(result[0]["required_inodes"], 10030)

    def test_temporary_peak_is_independent_for_each_filesystem_and_resource(self):
        requests = [StorageRequest("/verify", 500, 1, ("release", 0)),
                    StorageRequest("/srv/apps-a", 600, 2, ("release", 0)),
                    StorageRequest("/srv/apps-a", 900, 10, ("release", 1)),
                    StorageRequest("/srv/apps-b", 100, 40, ("release", 1)),
                    StorageRequest("/srv/apps-b", 50, 90, ("release", 2)),
                    StorageRequest("/artifacts", 75, 3)]
        rows = [self.row("/verify"), self.row("/srv/apps-a"),
                self.row("/srv/apps-b", device=2), self.row("/artifacts")]
        root, other = check_observations(rows, requests)
        self.assertEqual(root["required_bytes"], RESERVE + 75 + 1100)
        self.assertEqual(root["required_inodes"], 10000 + 3 + 10)
        self.assertEqual(other["required_bytes"], RESERVE + 100)
        self.assertEqual(other["required_inodes"], 10000 + 90)

    def test_small_tmpfs_has_independent_budget(self):
        requests = [StorageRequest("/var/www", 100, 10), StorageRequest("/tmp", 128 * 1024**2, 1000)]
        rows = [self.row("/var/www"), self.row("/tmp", device=2, free=233 * 1024**2)]
        result = check_observations(rows, requests)
        self.assertEqual(result[1]["shortfall_bytes"], 0)
        rows[1]["free_bytes"] = 100 * 1024**2
        self.assertGreater(check_observations(rows, requests)[1]["shortfall_bytes"], 0)

    def test_capacity_leaves_runtime_free_space_after_retained_allocations(self):
        requests = [StorageRequest("/artifacts", 2 * RESERVE),
                    StorageRequest("/var/www", free_floor=SETUP_FREE_MINIMUM),
                    StorageRequest("/opt/basaltwater", free_floor=SETUP_FREE_MINIMUM),
                    StorageRequest("/var/www", RESERVE // 4, phase=("release", 0)),
                    StorageRequest("/var/tmp", 128 * 1024**2, 1000, inode_floor=INODE_RESERVE)]
        rows = [self.row(path, free=3 * RESERVE) for path in ("/artifacts", "/var/www", "/opt/basaltwater")]
        rows.append(dict(self.row("/var/tmp", device=2, free=233 * 1024**2), free_inodes=9999))
        root, temporary = check_observations(rows, requests)
        self.assertEqual(root["required_bytes"], 2 * RESERVE + SETUP_FREE_MINIMUM)
        self.assertEqual(root["shortfall_bytes"], RESERVE)
        self.assertEqual(temporary["shortfall_bytes"], 0)
        self.assertEqual(temporary["shortfall_inodes"], 1001)

    def test_distinct_mounts_on_one_device_keep_space_for_both_trees(self):
        requests = [StorageRequest("/srv/apps", 100, 1, ("release", 0)),
                    StorageRequest("/verify", 100, 1, ("release", 0), reuse_on_mount_of="/srv/apps")]
        rows = [self.row("/srv/apps"), dict(self.row("/verify"), mount="/verify")]
        self.assertEqual(check_observations(rows, requests)[0]["required_bytes"], RESERVE + 200)
        rows[1]["mount"] = "/"
        self.assertEqual(check_observations(rows, requests)[0]["required_bytes"], RESERVE + 100)

    def test_inode_shortfall_and_unsupported_inode_reporting(self):
        requests = [StorageRequest("/var/www", inodes=20)]
        row = self.row("/var/www")
        row["free_inodes"] = 10
        self.assertEqual(check_observations([row], requests)[0]["shortfall_inodes"], 10010)
        row["inodes_supported"] = False
        self.assertEqual(check_observations([row], requests)[0]["shortfall_inodes"], 0)

    def test_malformed_or_incomplete_probe_refuses(self):
        requests = [StorageRequest("/var/www", inodes=20)]
        for rows in ([], [dict(self.row("/var/www"), device=True)], [self.row("/other")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_observations(rows, requests)

    def test_all_applications_and_separate_role_roots_enter_peak_budget(self):
        limits = dict(artifact_bytes=1024, artifact_entries=3, log_bytes=200, scratch_bytes=5000)
        plan = SimpleNamespace(request=dict(limits=limits), source_path="/private/source", deployment=dict(application="web"))
        endpoint = SimpleNamespace(host="target.example")
        selected = SimpleNamespace(endpoint=SimpleNamespace(host="builder.example"))
        config = SimpleNamespace(username="deploy", dry_run=False, build_target_enrollment=dict(policy=dict(applications=dict(
            web=dict(deployment_root="/srv/apps/web")))))
        with patch("lib.build_storage_preflight.probe", return_value=[]) as observe, \
             patch("lib.build_storage_preflight.os.stat", return_value=SimpleNamespace(st_size=700)):
            preflight_delivery_storage(config, selected, endpoint, [plan, plan])
        target, builder = observe.call_args_list
        self.assertEqual(target.kwargs["role"], "target")
        self.assertEqual(target.kwargs["setup_user"], "deploy")
        self.assertTrue(target.kwargs["recover"])
        self.assertEqual(builder.kwargs["role"], "host")
        self.assertNotIn("recover", builder.kwargs)
        self.assertEqual(builder.kwargs["builder_admission"], (2 * (700 + 5000 + 1024 + 200 + MAX_DESCRIPTOR_BYTES + 1024), 2))
        requests = {request.path: request for request in builder.args[1]}
        self.assertEqual(requests["/var/lib/basaltwater/build-host/inputs"].bytes, 1400)
        self.assertEqual(requests["/var/lib/basaltwater/build-host/scratch"].bytes, 5000)
        self.assertEqual(requests["/var/lib/basaltwater/build-host/logs"].bytes, 400)
        self.assertIn("/var/tmp", requests)
        target_requests = target.args[1]
        self.assertIn(StorageRequest("/var/tmp", 128 * 1024**2, 1000, inode_floor=INODE_RESERVE), target_requests)
        self.assertIn(StorageRequest("/home/deploy", free_floor=SETUP_FREE_MINIMUM), target_requests)
        app_tree = 1024 + 11 * 8192
        split_roles = {"/var/lib/basaltwater/build-target/artifacts": 2,
                       "/var/lib/basaltwater/build-target/verify": 3, "/srv/apps": 4}
        rows = [self.row(path, device=split_roles.get(path, 1))
                for path in dict.fromkeys(request.path for request in target_requests)]
        artifact_fs, _, release_fs, verify_fs = check_observations(rows, target_requests)
        self.assertEqual(artifact_fs["required_inodes"], 10000 + 2 * 8 + 11)
        self.assertEqual(verify_fs["required_bytes"], SETUP_FREE_MINIMUM)
        self.assertEqual(release_fs["required_bytes"], SETUP_FREE_MINIMUM + 2 * app_tree)

    def test_six_apps_count_retained_trees_and_largest_refresh_on_shared_mount(self):
        def observe(_endpoint, requests, *, phase, role, setup_user="", builder_admission=None, recover=False):
            self.assertFalse(recover)
            if role == "host":
                return []
            rows = [dict(self.row(path, free=6 * 1024**3), free_inodes=10**6)
                    for path in dict.fromkeys(request.path for request in requests)]
            return check_observations(rows, requests)

        applications = {f"app-{index}": {"deployment_root": f"/var/www/app-{index}"}
                        for index in range(6)}
        config = SimpleNamespace(username="deploy", dry_run=True,
                                 build_target_enrollment=dict(policy=dict(applications=applications)))
        with patch("lib.build_storage_preflight.probe", side_effect=observe), \
             patch("lib.build_storage_preflight.os.stat", return_value=SimpleNamespace(st_size=700)):
            for entries, required, inodes in (
                (65536, 6272 * 1024**2 + 13 * 65536, 469856),
                (32768, 4608 * 1024**2 + 12 * 65536, 240480),
            ):
                with self.subTest(entries=entries):
                    limits = dict(DEFAULT_POLICY_LIMITS, artifact_entries=entries)
                    plans = [SimpleNamespace(request=dict(limits=limits), source_path="/private/source",
                                             deployment=dict(application=app)) for app in applications]
                    result = preflight_delivery_storage(config, SimpleNamespace(endpoint=None), None, plans)
                    row, = result["target"]
                    self.assertEqual(row["required_bytes"], required)
                    self.assertEqual(row["required_inodes"], inodes)
                    self.assertEqual(row["shortfall_bytes"], max(0, required - 6 * 1024**3))
                    self.assertEqual(row["shortfall_inodes"], 0)
                    self.assertEqual(row["paths"].count("/var/www"), 1)

    def test_probe_is_pinned_read_only_ssh_and_refuses_shortfall(self):
        endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        requests = [StorageRequest("/var/www", 1024, 20), StorageRequest("/var/www")]
        row = dict(self.row("/var/www", free=1), free_inodes=5)
        with patch("lib.build_storage_preflight.subprocess.run", return_value=SimpleNamespace(
                stdout=json.dumps([row]).encode())) as run:
            with self.assertRaisesRegex(ValueError, "target delivery") as refusal:
                probe(endpoint, requests, phase="target delivery", role="target", setup_user="deploy")
            message = str(refusal.exception)
            self.assertIn("/ needs 512.00 MB free and has 1 B", message)
            self.assertIn("/ needs 10,020 free inodes and has 5", message)
            self.assertIn("estimate uses the configured build limits", message)
            self.assertIn("--pressure --payloads --target-mib 513 --min-free-inodes 10020 --summary --account deploy",
                          message)
            self.assertIn("--build-target-auto --build-limit artifact_bytes BYTES", message)
            self.assertIn("--build-limit artifact_entries COUNT --dry-run", message)
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertIn("IdentityAgent=none", command)
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertIn("root@target.example", command)
            self.assertIn("-B", command[-1])
            self.assertEqual(shlex.split(command[-1])[-2:], ["target", "deploy"])
            self.assertEqual(json.loads(shlex.split(command[-1])[-3]), ["/var/www"])

    def test_target_recovery_uses_only_constrained_mounts_and_reads_capacity_again(self):
        endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        paths = [StorageRequest("/srv/app", 1024, 20), StorageRequest("/var/www"), StorageRequest("/tmp")]
        initial = [dict(self.row("/srv/app", free=1), mount="/srv", free_inodes=5),
                   self.row("/var/www", free=1), self.row("/tmp", device=2)]
        enough = [dict(self.row("/srv/app"), mount="/srv"), self.row("/var/www"), initial[2]]
        response = lambda rows: SimpleNamespace(stdout=json.dumps(rows).encode())
        with patch("lib.build_storage_preflight.subprocess.run", side_effect=[
            response(initial), SimpleNamespace(returncode=0), response(enough),
        ]) as run:
            rows = probe(endpoint, paths, phase="target delivery", role="target", setup_user="deploy", recover=True)
        self.assertTrue(all(not row["shortfall_bytes"] and not row["shortfall_inodes"] for row in rows))
        first, cleanup, second = run.call_args_list
        self.assertEqual(first, second)
        self.assertIn("StrictHostKeyChecking=yes", cleanup.args[0])
        self.assertIn("root@target.example", cleanup.args[0])
        command = shlex.split(cleanup.args[0][-1])
        self.assertEqual(command[-3:-1], [TARGET_RECOVERY, "deploy"])
        self.assertEqual(json.loads(command[-1]), [["/srv", 1, RESERVE + 1024, 10020],
                                                  ["/", 1, RESERVE + 1024, 10020]])

    def test_sufficient_target_capacity_skips_cleanup(self):
        endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        paths = [StorageRequest("/var/www", 1024, 20)]
        physical = SimpleNamespace(stdout=json.dumps([self.row("/var/www")]).encode())
        with patch("lib.build_storage_preflight.subprocess.run", return_value=physical) as run:
            probe(endpoint, paths, phase="target delivery", role="target", recover=True)
        run.assert_called_once()

    def test_target_recovery_reports_fresh_shortfall_and_does_not_repeat(self):
        endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        paths = [StorageRequest("/var/www", 1024, 20)]
        first = SimpleNamespace(stdout=json.dumps([self.row("/var/www", free=1)]).encode())
        second = SimpleNamespace(stdout=json.dumps([self.row("/var/www", free=10)]).encode())
        for status in (os.EX_OK, os.EX_UNAVAILABLE, os.EX_TEMPFAIL):
            with self.subTest(status=status), patch("lib.build_storage_preflight.subprocess.run", side_effect=[
                first, SimpleNamespace(returncode=status), second,
            ]) as run:
                with self.assertRaisesRegex(ValueError, r"Insufficient storage.*has 10 B"):
                    probe(endpoint, paths, phase="target delivery", role="target", recover=True)
                self.assertEqual(run.call_count, 3)

    def test_target_recovery_does_not_proceed_after_unconfirmed_completion(self):
        endpoint = SSHEndpoint("target.example", "unused", "/private/key", "/private/pins", "deploy")
        physical = SimpleNamespace(stdout=json.dumps([self.row("/var/www", free=1)]).encode())
        with patch("lib.build_storage_preflight.subprocess.run", side_effect=[
            physical, subprocess.TimeoutExpired("private command", 620),
        ]) as run:
            with self.assertRaisesRegex(ValueError, "Could not confirm target storage cleanup finished"):
                probe(endpoint, [StorageRequest("/var/www")], phase="target delivery", role="target", recover=True)
            self.assertEqual(run.call_count, 2)

    def test_target_recovery_revalidates_mounts_and_uses_existing_cleanup(self):
        limits = [["/", 1, 900, 100], ["/tmp", 2, 900, 100], ["/srv", 3, 900, 100], ["/var", 4, 900, 100]]
        devices = {"/": 1, "/tmp": 2, "/srv": 3, "/var": 8}
        volumes = {
            "/": dict(mount="/", free_bytes=1000, total_bytes=2000, free_inodes=20,
                      total_inodes=1000, inodes_supported=True),
            "/tmp": dict(mount="/tmp", free_bytes=1000, total_bytes=2000, free_inodes=1000,
                         total_inodes=1000, inodes_supported=True),
            "/srv": dict(mount="/srv", free_bytes=20, total_bytes=500, free_inodes=1000,
                         total_inodes=1000, inodes_supported=True),
        }

        def runtime_path(path):
            mode = stat.S_IFREG | 0o644 if path.name == "build_target.py" else stat.S_IFDIR | 0o755
            return SimpleNamespace(st_mode=mode, st_uid=0)

        with patch.object(sys, "argv", ["-c", "deploy", json.dumps(limits)]), patch.object(sys, "path", sys.path[:]), \
             patch.dict(os.environ, clear=True), patch.object(Path, "lstat", runtime_path), \
             patch("runpy.run_path", return_value={"_trusted_libraries": lambda _root: None}), \
             patch("os.geteuid", return_value=0), patch("os.path.lexists", return_value=False), \
             patch("pwd.getpwnam", return_value=SimpleNamespace(pw_name="deploy")), \
             patch("os.stat", side_effect=lambda mount: SimpleNamespace(st_dev=devices[mount])), \
             patch("lib.maintenance_lock.maintenance_lock", return_value=nullcontext(True)) as setup_lock, \
             patch("lib.managed_storage.storage_lock", return_value=nullcontext()) as storage_lock, \
             patch("lib.managed_storage.filesystem", side_effect=volumes.__getitem__), \
             patch("lib.managed_storage._cleanup_preflight_pressure") as cleanup:
            with self.assertRaises(SystemExit) as result:
                exec(compile(TARGET_RECOVERY, "<target-recovery>", "exec"), {})
        self.assertEqual(result.exception.code, os.EX_OK)
        setup_lock.assert_called_once_with(build_slot=False)
        storage_lock.assert_called_once_with(cleanup=True)
        cleanup.assert_called_once_with("target delivery", [volumes["/"] | dict(required_bytes=900, required_inodes=100)],
                                        ["deploy"])

    def test_builder_storage_ssh_failure_reports_endpoint_and_omits_subprocess_data(self):
        endpoint = SSHEndpoint("builder.example", "unused", "/private/key", "/private/pins", "deploy")
        failure = subprocess.CalledProcessError(255, ["private-command"], stderr=b"private-remote-output")
        with patch("lib.build_storage_preflight.subprocess.run", side_effect=failure), \
             self.assertRaisesRegex(ValueError, r"builder admission on builder\.example over pinned root SSH") as caught:
            probe(endpoint, [StorageRequest("/var/lib/store", inodes=10)], phase="builder admission", role="host")
        self.assertNotIn("private-", str(caught.exception))

    def test_builder_storage_binds_the_enrolled_key_to_its_root_connection(self):
        endpoint = SSHEndpoint("builder.example", "unused", "/private/key", "/private/pins", "deploy",
                               enrolled_public_key="selected public key")
        requests = [StorageRequest("/var/lib/store", inodes=10)]
        row = self.row("/var/lib/store")
        with patch("lib.build_storage_preflight.reuse_strict_root_connection", return_value=nullcontext()) as reuse, \
             patch("lib.build_storage_preflight.subprocess.run", return_value=SimpleNamespace(
                 stdout=json.dumps([row]).encode())):
            probe(endpoint, requests, phase="builder admission", role="host")
        reuse.assert_called_once_with(endpoint.host, identity_file=endpoint.identity_file,
                                      known_hosts_path=endpoint.known_hosts_file, port=endpoint.port,
                                      enrolled_public_key=endpoint.enrolled_public_key)

    def test_builder_logical_shortfall_blocks_even_with_physical_space(self):
        endpoint = SSHEndpoint("builder.example", "unused", "/private/key", "/private/pins", "deploy")
        paths = [StorageRequest("/var/lib/store")]
        physical = SimpleNamespace(stdout=json.dumps([self.row(paths[0].path)]).encode())
        capacity = {"schema": 1, "inputs": {"byte_headroom": 969 * 1024**2, "slot_headroom": 113},
                    "jobs": {"record_headroom": 4081, "draining": False}}
        with patch("lib.build_storage_preflight.subprocess.run", side_effect=[
            physical, SimpleNamespace(stdout=json.dumps(capacity).encode()),
        ]) as run:
            with self.assertRaisesRegex(ValueError, "needs 24.00 GB of logical admission headroom"):
                probe(endpoint, paths, phase="builder admission", role="host", builder_admission=(24 * 1024**3, 6))
        self.assertIn("--inspect-capacity", run.call_args.args[0][-1])

    def test_admin_probe_requires_both_absences_for_the_exact_request(self):
        endpoint = SSHEndpoint("builder.example", "unused", "/private/key", "/private/pins", "deploy")
        request_id = "a" * 32
        empty = {"request_id": request_id, "input_retained": False, "job_retained": False}
        for request, may_retry in ((empty, True), (empty | {"input_retained": True}, False),
                                   (empty | {"job_retained": True}, False), ({}, False),
                                   (empty | {"request_id": "b" * 32}, False)):
            with self.subTest(request=request), patch("lib.build_storage_preflight.subprocess.run", return_value=
                    SimpleNamespace(stdout=json.dumps({"schema": 1, "request": request}).encode())) as run:
                if may_retry:
                    require_unadmitted_request(endpoint, request_id)
                else:
                    with self.assertRaisesRegex(ValueError, "no job or input record"):
                        require_unadmitted_request(endpoint, request_id)
                self.assertIn(f"--request-id {request_id}", run.call_args.args[0][-1])
