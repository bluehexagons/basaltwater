"""Offline safety contract for bounded rootless Podman image cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, mock_open, patch

from lib import maintenance_defaults
from lib import podman_cleanup as cleanup


def _image(identifier: str, *, created: int, tags=None, containers=0, labels=None, size=1000) -> dict:
    return {"Id": identifier, "Created": created, "RepoTags": tags, "Containers": containers,
            "Labels": labels, "Size": size}


def _map_denial(helper="newuidmap", mapping="uid_map", *, wrapped=False, internal_status=False) -> str:
    message = (f'running `/usr/bin/{helper} 783 0 1000 1 1 100000 65536`: '
               f'{helper}: write to {mapping} failed: Operation not permitted\n')
    failure = f'cannot set up namespace using "/usr/bin/{helper}": exit status 1'
    if internal_status:
        failure = ('invalid internal status, try resetting the pause process with '
                   '"/usr/bin/podman system migrate": ' + failure)
    else:
        failure = 'Error: ' + failure
    if wrapped:
        message = 'time="2026-10-24T16:09:41-05:00" level=error msg=' + json.dumps(message) + '\n'
        if internal_status:
            failure = 'time="2026-10-24T16:09:41-05:00" level=error msg=' + json.dumps(failure)
    return message + failure + '\n'


_RESTRICTED_STATUS = b"Name:\tpython3\nNoNewPrivs:\t1\nCapBnd:\t0000000000000000\n"


class PodmanCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.graph = self.home / "podman-store"
        self.graph.mkdir(mode=0o700)
        self.now = 2_000_000_000
        self.cutoff_age = 10 * 86400
        self.images = [
            _image("a" * 64, created=self.now - self.cutoff_age, size=4096),
            _image("b" * 64, created=self.now - self.cutoff_age, tags=["kept:latest"]),
            _image("c" * 64, created=self.now - self.cutoff_age, containers=1),
            _image("d" * 64, created=self.now - 3600),
            _image("e" * 64, created=self.now - self.cutoff_age,
                   labels={maintenance_defaults.PODMAN_KEEP_LABEL: "true"}),
        ]
        self.commands = []
        self.free = [30 * 1024**3]
        self.disk_reads = 0

        def run(command, **kwargs):
            self.commands.append((command, kwargs))
            if "info" in command:
                payload = {"host": {"serviceIsRemote": False, "security": {"rootless": True}},
                           "store": {"graphRoot": str(self.graph),
                                     "containerStore": {"running": 0}}}
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            if command[2:4] == ["image", "ls"]:
                return subprocess.CompletedProcess(command, 0, json.dumps(self.images), "")
            if command[2:3] == ["ps"]:
                return subprocess.CompletedProcess(command, 0, "[]", "")
            if command[2:4] == ["image", "rm"] or command[2:3] == ["untag"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[1:2] == ["rm"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            raise AssertionError("unexpected mocked Podman command")

        self.run = run
        patches = [
            patch.object(cleanup, "_home_and_identity", return_value=(str(self.home), os.getuid())),
            patch.object(cleanup.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))),
            patch.object(cleanup, "_mounts", return_value={str(self.home): "ext4"}),
            patch.object(cleanup.shutil, "which", side_effect=lambda name, **_: f"/usr/bin/{name}"),
            patch.object(cleanup, "_process_activity", return_value=("eligible", None)),
            patch.object(cleanup, "run_captured", side_effect=run),
            patch.object(cleanup.time, "time", return_value=self.now),
            patch.object(cleanup.shutil, "disk_usage", side_effect=self.disk_usage),
            patch.dict(os.environ, {"CONTAINER_HOST": "", "CONTAINER_CONNECTION": ""}),
        ]
        self.stack = [item.start() for item in patches]
        self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

    def disk_usage(self, _path):
        value = self.free[min(self.disk_reads, len(self.free) - 1)]
        self.disk_reads += 1
        return SimpleNamespace(total=40 * 1024**3, used=40 * 1024**3 - value, free=value)

    def test_preview_includes_old_tagged_images_and_explains_retention(self):
        result = cleanup.clean_podman_images()
        self.assertEqual(result["status"], "preview")
        self.assertFalse(result["cleanup_executed"])
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["candidate_ids"], ["a" * 64, "b" * 64])
        self.assertEqual(result["image_estimate_bytes"], 5096)
        self.assertEqual(result["retained_counts"], {"recent": 1, "container_referenced": 1, "keep_label": 1, "dependent_image": 0})
        self.assertEqual(result["age_basis"], "created")
        self.assertEqual(len(self.commands), 3)
        self.assertFalse((self.home / ".local").exists())
        self.assertTrue(all(call[0][:2] == ["/usr/bin/podman", "--remote=false"]
                            for call in self.commands))

    def test_apply_uses_only_exact_ids_without_force_or_parent_pruning_and_measures_delta(self):
        self.free.append(29 * 1024**3)
        result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        self.assertTrue(result["cleanup_executed"])
        self.assertEqual(result["free_bytes_change"], -1024**3)
        command, kwargs = self.commands[-1]
        self.assertEqual(command, [
            "/usr/bin/podman", "--remote=false", "image", "rm", "--no-prune", "--ignore",
            "a" * 64, "b" * 64,
        ])
        self.assertLessEqual(kwargs["timeout"], cleanup._PRUNE_TIMEOUT)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(kwargs["max_bytes"], cleanup._OUTPUT_LIMIT)
        for unsafe in ("--all", "--force", "--external", "--build-cache", "system", "volume", "prune"):
            self.assertNotIn(unsafe, command)
        self.assertTrue(any("parent pruning disabled" in note for note in result["notes"]))

    def test_applied_cleanup_preserves_pinned_parent_and_persistent_cache_sentinel(self):
        cache = self.graph / "cache-mount-sentinel"
        cache.write_text("keep cached build data")
        parent = _image("a" * 64, created=self.now - self.cutoff_age,
                        labels={maintenance_defaults.PODMAN_KEEP_LABEL: ""})
        child = _image("b" * 64, created=self.now - self.cutoff_age)
        child["ParentId"] = parent["Id"]
        self.images = [parent, child]
        def native_contract(command, **kwargs):
            if command[2:4] == ["image", "prune"] and "--all" in command:
                cache.unlink()  # Podman 5.4.2 implicit cache-mount cleanup.
            if command[2:4] == ["image", "rm"]:
                if "--no-prune" not in command:
                    self.images.remove(parent)  # Recursive removal ignores its keep label.
                self.assertNotIn(parent["Id"], command)
                self.images.remove(child)
            return self.run(command, **kwargs)
        with patch.object(cleanup, "run_captured", side_effect=native_contract):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        self.assertIn(parent, self.images)
        self.assertEqual(cache.read_text(), "keep cached build data")

    def test_children_removed_before_parents_and_ancestors_of_kept_images_retained(self):
        parent = _image("a" * 64, created=self.now - self.cutoff_age)
        child = _image("b" * 64, created=self.now - self.cutoff_age)
        child["ParentId"] = parent["Id"]
        self.images = [parent, child]
        result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(self.commands[-1][0][-2:], [child["Id"], parent["Id"]])
        child["Labels"] = {maintenance_defaults.PODMAN_KEEP_LABEL: ""}
        result = cleanup.clean_podman_images()
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["retained_counts"]["dependent_image"], 1)

    def test_multi_tag_image_is_untagged_by_exact_id_before_nonforced_removal(self):
        self.images = [_image("a" * 64, created=self.now - self.cutoff_age,
                              tags=["localhost/reused:v1", "localhost/reused:v2"])]
        result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        self.assertEqual(self.commands[-2][0], ["/usr/bin/podman", "--remote=false", "untag", "a" * 64])
        self.assertEqual(self.commands[-1][0], ["/usr/bin/podman", "--remote=false", "image", "rm",
                                               "--no-prune", "--ignore", "a" * 64])

    def test_native_names_and_duplicate_tags_count_one_image_once(self):
        self.images = [
            _image("a" * 64, created=self.now - self.cutoff_age),
            _image("a" * 64, created=self.now - self.cutoff_age),
        ]
        for row in self.images:
            row["Names"] = ["localhost/reused:v1", "localhost/reused:other"]
        result = cleanup.clean_podman_images()
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["image_estimate_bytes"], 1000)
        self.images[1]["Containers"] = 1
        self.assertEqual(cleanup.clean_podman_images()["issue"], "inconsistent_image_inventory")

    def test_old_image_references_are_rechecked_after_builder_removal(self):
        self.images = [_image("a" * 64, created=self.now - self.cutoff_age, containers=1)]
        def removing(command, **kwargs):
            if command[1:2] == ["rm"]:
                self.images[0]["Containers"] = 0
            return self.run(command, **kwargs)
        with patch.object(cleanup, "plan_builders", return_value={"candidate_ids": ["f" * 64], "retained_counts": {}}), \
                patch.object(cleanup, "builder_is_removable", return_value=True), \
                patch.object(cleanup, "run_captured", side_effect=removing):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        self.assertEqual(result["builders_removed"], 1)
        self.assertEqual(result["candidate_count"], 1)
        self.assertIn((["/usr/bin/buildah", "rm", "f" * 64]), [c for c, _ in self.commands])
        self.assertEqual(self.commands[-1][0][2:4], ["image", "rm"])

    def test_builder_changed_or_activity_started_before_removal_is_retained(self):
        self.images = []
        plan = {"candidate_ids": ["f" * 64], "retained_counts": {}}
        with patch.object(cleanup, "plan_builders", return_value=plan), \
                patch.object(cleanup, "builder_is_removable", return_value=False):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "preview")
        self.assertFalse(result["cleanup_attempted"])
        with patch.object(cleanup, "plan_builders", return_value=plan), \
                patch.object(cleanup, "builder_is_removable", return_value=True), \
                patch.object(cleanup, "_process_activity", side_effect=[("eligible", None), ("eligible", None), ("deferred_active", "active_container_workload")]):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "deferred_active")
        self.assertFalse(result["cleanup_attempted"])

    def test_failed_builder_removal_is_uncertain_and_not_retried(self):
        def failing(command, **kwargs):
            if command[1:2] == ["rm"]:
                self.commands.append((command, kwargs))
                return subprocess.CompletedProcess(command, 125, "", "private output")
            return self.run(command, **kwargs)
        with patch.object(cleanup, "plan_builders", return_value={"candidate_ids": ["f" * 64], "retained_counts": {}}), \
                patch.object(cleanup, "builder_is_removable", return_value=True), \
                patch.object(cleanup, "run_captured", side_effect=failing):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["issue"], "builder_removal_uncertain")
        self.assertEqual(sum(c[1:2] == ["rm"] for c, _ in self.commands), 1)

    def test_cleanup_deadline_stops_before_any_mutation(self):
        with patch.object(cleanup.time, "monotonic", side_effect=[0, cleanup._CLEANUP_SECONDS + 1]):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "deferred_unknown")
        self.assertEqual(result["issue"], "podman_probe_timeout")
        self.assertFalse(self.commands)

    def test_low_space_uses_one_day_retention_and_shared_threshold_formula(self):
        self.free[0] = 7 * 1024**3
        result = cleanup.clean_podman_images()
        self.assertTrue(result["pressure"])
        self.assertEqual(result["retention_days"], maintenance_defaults.PODMAN_IMAGE_PRESSURE_RETENTION_DAYS)
        self.assertEqual(result["cutoff_epoch"], self.now - 86400)
        self.assertEqual(result["pressure_threshold_bytes"], min(
            maintenance_defaults.USER_CACHE_FREE_MAX_BYTES,
            max(maintenance_defaults.USER_CACHE_FREE_MIN_BYTES, (40 * 1024**3) // 5),
        ))

    def test_apply_under_pressure_uses_one_day_cutoff(self):
        self.free[0] = 1024**3
        self.images = [_image("a" * 64, created=self.now - 2 * 86400),
                       _image("b" * 64, created=self.now - 12 * 3600)]
        result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        self.assertEqual(result["cutoff_epoch"], self.now - 86400)
        self.assertEqual(self.commands[-1][0][-1], "a" * 64)
        self.assertNotIn("b" * 64, self.commands[-1][0])

    def test_native_store_configuration_is_preserved_for_probes_and_prune(self):
        configuration = {"XDG_RUNTIME_DIR": str(self.home / "runtime"),
                         "XDG_CONFIG_HOME": str(self.home / "config"),
                         "CONTAINERS_STORAGE_CONF": str(self.home / "storage.conf")}
        with patch.dict(os.environ, configuration):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "cleaned")
        for _argv, options in self.commands:
            self.assertEqual({key: options["env"][key] for key in configuration}, configuration)

    def test_nonlocal_or_shared_writable_graph_root_is_refused(self):
        with patch.object(cleanup, "_mounts", return_value={str(self.home): "nfs4"}):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["issue"], "unsafe_graph_root")
        self.assertFalse(result["cleanup_attempted"])
        self.graph.chmod(0o777)
        result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["issue"], "unsafe_graph_root")

    def test_malformed_security_metadata_defers_without_prune(self):
        def malformed(command, **kwargs):
            result = self.run(command, **kwargs)
            if "info" in command:
                payload = json.loads(result.stdout)
                payload["host"]["security"] = []
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            return result
        with patch.object(cleanup, "run_captured", side_effect=malformed):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "deferred_unknown")
        self.assertEqual(result["issue"], "invalid_podman_info")
        self.assertFalse(result["cleanup_attempted"])

    def test_restricted_map_denial_stops_after_initial_probe_without_leaking_output(self):
        for apply, helper, mapping, wrapped in ((False, "newuidmap", "uid_map", False),
                                                (True, "newuidmap", "uid_map", False),
                                                (True, "newgidmap", "gid_map", False),
                                                (False, "newuidmap", "uid_map", True),
                                                (True, "newuidmap", "uid_map", True),
                                                (True, "newgidmap", "gid_map", True)):
            with self.subTest(apply=apply, helper=helper, wrapped=wrapped), \
                    patch.object(cleanup, "_command", return_value=subprocess.CompletedProcess(
                        [], 125, "stdout secret",
                        _map_denial(helper, mapping, wrapped=wrapped).replace("exit status 1", "exit status1") + "stderr secret\n",
                    )) as command, patch("builtins.open", mock_open(read_data=_RESTRICTED_STATUS)) as source, \
                    patch.object(cleanup, "plan_builders") as builders, \
                    patch.object(cleanup, "_process_activity") as activity:
                result = cleanup.clean_podman_images(apply=apply)
            self.assertEqual(result["status"], "deferred_restricted")
            self.assertEqual(result["issue"], "namespace_helper_restricted")
            self.assertEqual(result["issues"], ["namespace_helper_restricted"])
            self.assertIs(result["cleanup_attempted"], False)
            self.assertIs(result["cleanup_executed"], False)
            self.assertEqual(result["candidate_count"], 0)
            self.assertNotIn("secret", json.dumps(result))
            command.assert_called_once()
            self.assertEqual(command.call_args.args[2], ["info", "--format", "json"])
            source.assert_called_once_with("/proc/self/status", "rb")
            source().read.assert_called_once_with(cleanup._SELF_STATUS_LIMIT + 1)
            builders.assert_not_called()
            activity.assert_not_called()
            self.assertEqual(self.disk_reads, 0)

    def test_unrelated_info_diagnostics_are_not_expected_security_deferrals(self):
        for diagnostic in (
            "Operation not permitted", "database unavailable", "",
            "newuidmap: write to uid_map failed: Operation not permitted\n",
            'Error: cannot set up namespace using "/usr/bin/newuidmap": exit status 1\n',
            _map_denial().replace("uid_map", "gid_map"),
            _map_denial().replace("Operation not permitted", "Permission denied"),
            _map_denial().replace('using "/usr/bin/newuidmap"', 'using "/usr/bin/newgidmap"'),
            _map_denial(wrapped=True).replace("level=error", "level=warning"),
            _map_denial(wrapped=True).replace("msg=", "message="),
            _map_denial(wrapped=True).replace('msg="running', 'msg="\\q running'),
            _map_denial(wrapped=True, internal_status=True).replace("Operation not permitted", "Permission denied"),
            _map_denial(wrapped=True, internal_status=True).replace("podman system migrate", "podman system reset"),
            _map_denial(wrapped=True, internal_status=True).replace('using \\"/usr/bin/newuidmap\\"', 'using \\"/usr/bin/newgidmap\\"'),
            _map_denial(wrapped=True, internal_status=True).replace("exit status 1", "exit status 2"),
            _map_denial(wrapped=True, internal_status=True).splitlines()[-1],
        ):
            with self.subTest(diagnostic=diagnostic), \
                    patch.object(cleanup, "_command", return_value=subprocess.CompletedProcess(
                        [], 125, "", diagnostic,
                    )) as command, patch("builtins.open", mock_open(read_data=_RESTRICTED_STATUS)) as source:
                result = cleanup.clean_podman_images(apply=True)
            self.assertEqual(result["status"], "deferred_unknown")
            self.assertEqual(result["issue"], "podman_info_failed")
            self.assertFalse(result["cleanup_attempted"])
            self.assertFalse(result["cleanup_executed"])
            command.assert_called_once()
            source.assert_not_called()

    def test_native_internal_status_map_denial_is_a_skip_without_migration_or_cleanup(self):
        for apply in (False, True):
            for helper, mapping in (("newuidmap", "uid_map"), ("newgidmap", "gid_map")):
                with self.subTest(apply=apply, helper=helper), \
                        patch.object(cleanup, "_command", return_value=subprocess.CompletedProcess(
                            [], 1, "stdout secret",
                            _map_denial(helper, mapping, wrapped=True, internal_status=True),
                        )) as command, patch("builtins.open", mock_open(read_data=_RESTRICTED_STATUS)), \
                        patch.object(cleanup, "plan_builders") as builders, \
                        patch.object(cleanup, "_process_activity") as activity:
                    result = cleanup.clean_podman_images(apply=apply)
                self.assertEqual(result["status"], "deferred_restricted")
                self.assertEqual(result["issue"], "namespace_helper_restricted")
                self.assertFalse(result["cleanup_attempted"])
                self.assertFalse(result["cleanup_executed"])
                self.assertNotIn("secret", json.dumps(result))
                command.assert_called_once()
                self.assertEqual(command.call_args.args[2], ["info", "--format", "json"])
                builders.assert_not_called()
                activity.assert_not_called()
                self.assertEqual(self.disk_reads, 0)

    def test_map_denial_needs_complete_current_kernel_restriction_evidence(self):
        for raw in (
            _RESTRICTED_STATUS.replace(b"NoNewPrivs:\t1", b"NoNewPrivs:\t0"),
            _RESTRICTED_STATUS.replace(b"0000000000000000", b"0000000000000001"),
            b"NoNewPrivs:\t1\n", b"CapBnd:\t0000000000000000\n",
            _RESTRICTED_STATUS + b"NoNewPrivs:\t1\n",
            _RESTRICTED_STATUS + b"CapBnd:\t0000000000000000\n",
            _RESTRICTED_STATUS.replace(b"0000000000000000", b"0x0"),
            _RESTRICTED_STATUS.replace(b"NoNewPrivs:\t1", b"NoNewPrivs:\ttrue"),
            _RESTRICTED_STATUS.rstrip(b"\n"),
            _RESTRICTED_STATUS + b"x" * cleanup._SELF_STATUS_LIMIT,
            PermissionError(), FileNotFoundError(),
        ):
            source = mock_open(read_data=raw if isinstance(raw, bytes) else b"")
            if isinstance(raw, OSError):
                source.side_effect = raw
            with self.subTest(raw=repr(raw)[:100]), \
                    patch.object(cleanup, "_command", return_value=subprocess.CompletedProcess(
                        [], 125, "", _map_denial(),
                    )) as command, patch("builtins.open", source):
                result = cleanup.clean_podman_images(apply=True)
            self.assertEqual(result["status"], "deferred_unknown")
            self.assertEqual(result["issue"], "podman_info_failed")
            self.assertFalse(result["cleanup_attempted"])
            self.assertFalse(result["cleanup_executed"])
            command.assert_called_once()

    def test_successful_restricted_probe_continues_to_inventory_and_cleanup(self):
        for apply in (False, True):
            self.commands.clear()
            with self.subTest(apply=apply), \
                    patch("builtins.open", mock_open(read_data=_RESTRICTED_STATUS)) as source:
                result = cleanup.clean_podman_images(apply=apply)
            self.assertEqual(result["status"], "cleaned" if apply else "preview")
            self.assertEqual(result["cleanup_executed"], apply)
            self.assertEqual(result["candidate_count"], 2)
            self.assertTrue(any(command[2:4] == ["image", "ls"] for command, _ in self.commands))
            source.assert_not_called()

    def test_candidate_preview_is_bounded_while_count_remains_complete(self):
        self.images = [
            _image(f"{index:064x}", created=self.now - 10 * 86400)
            for index in range(cleanup._PREVIEW_LIMIT + 3)
        ]
        result = cleanup.clean_podman_images()
        self.assertEqual(result["candidate_count"], cleanup._PREVIEW_LIMIT + 3)
        self.assertEqual(len(result["candidate_ids"]), cleanup._PREVIEW_LIMIT)
        self.assertTrue(result["candidate_preview_truncated"])

    def test_apply_accepts_existing_state_root_and_creates_private_lock(self):
        state = self.home / ".local/state/basaltwater"
        state.mkdir(parents=True, mode=0o755)
        state.parent.chmod(0o755)
        state.parent.parent.chmod(0o755)
        state.chmod(0o755)
        self.images = []

        result = cleanup.clean_podman_images(apply=True)

        self.assertEqual(result["status"], "preview")
        self.assertIsNone(result["issue"])
        self.assertEqual(state.stat().st_mode & 0o777, 0o755)
        self.assertEqual((state / "locks").stat().st_mode & 0o777, 0o700)
        lock = state / "locks/podman-image-cleanup.lock"
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_apply_refuses_shared_write_access_and_nonprivate_locks_directory(self):
        state = self.home / ".local/state/basaltwater"
        lock_dir = state / "locks"
        lock_dir.mkdir(parents=True)
        state.parent.chmod(0o755)
        state.parent.parent.chmod(0o755)
        for state_mode, lock_mode in ((0o775, 0o700), (0o755, 0o755)):
            with self.subTest(state_mode=state_mode, lock_mode=lock_mode):
                state.chmod(state_mode)
                lock_dir.chmod(lock_mode)
                result = cleanup.clean_podman_images(apply=True)
                self.assertEqual(result["issue"], "unsafe_lock_path")
                self.assertFalse(self.commands)

    def test_lock_busy_and_active_process_defer_before_inventory_or_mutation(self):
        with patch.object(cleanup.fcntl, "flock", side_effect=BlockingIOError):
            locked = cleanup.clean_podman_images(apply=True)
        self.assertEqual(locked["status"], "deferred_active")
        self.assertEqual(locked["issue"], "cleanup_already_running")
        self.assertFalse(self.commands)

        self.commands.clear()
        with patch.object(cleanup, "_process_activity", return_value=("deferred_active", "active_container_workload")):
            active = cleanup.clean_podman_images(apply=True)
        self.assertEqual(active["status"], "deferred_active")
        self.assertEqual(len(self.commands), 1)  # engine info only

    def test_unknown_process_inventory_malformed_image_data_and_running_containers_defer(self):
        with patch.object(cleanup, "_process_activity", side_effect=cleanup._Unknown("process_inventory_incomplete")):
            result = cleanup.clean_podman_images()
        self.assertEqual(result["status"], "deferred_unknown")
        self.commands.clear()
        self.images = {"unexpected": "object"}
        result = cleanup.clean_podman_images()
        self.assertEqual(result["status"], "deferred_unknown")
        self.assertEqual(result["issue"], "invalid_image_inventory")

        self.commands.clear()
        self.images = []
        def running(command, **kwargs):
            result = self.run(command, **kwargs)
            if "info" in command:
                payload = json.loads(result.stdout)
                payload["store"]["containerStore"]["running"] = 1
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            return result
        with patch.object(cleanup, "run_captured", side_effect=running):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "deferred_active")
        self.assertEqual(result["issue"], "running_containers")

    def test_remote_rootful_and_unsafe_graph_root_are_refused(self):
        with patch.dict(os.environ, {"CONTAINER_HOST": "tcp://example.invalid"}):
            remote = cleanup.clean_podman_images(apply=True)
        self.assertEqual(remote["issue"], "remote_selection_unsupported")
        self.assertFalse(self.commands)

        def rootful(command, **kwargs):
            result = self.run(command, **kwargs)
            if "info" in command:
                payload = json.loads(result.stdout)
                payload["host"]["security"]["rootless"] = False
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            return result
        with patch.object(cleanup, "run_captured", side_effect=rootful):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["issue"], "rootful_engine_unsupported")

        self.commands.clear()
        def outside(command, **kwargs):
            result = self.run(command, **kwargs)
            if "info" in command:
                payload = json.loads(result.stdout)
                payload["store"]["graphRoot"] = "/tmp"
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            return result
        with patch.object(cleanup, "run_captured", side_effect=outside):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "deferred_unknown")
        self.assertEqual(result["issue"], "unsafe_graph_root")

    def test_prune_timeout_or_failure_is_uncertain_and_never_retried(self):
        attempts = 0

        def timeout(command, **kwargs):
            nonlocal attempts
            if command[2:4] == ["image", "rm"]:
                attempts += 1
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return self.run(command, **kwargs)
        with patch.object(cleanup, "run_captured", side_effect=timeout):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "uncertain")
        self.assertTrue(result["cleanup_attempted"])
        self.assertFalse(result["cleanup_executed"])
        self.assertEqual(attempts, 1)

        self.commands.clear()
        def failure(command, **kwargs):
            if command[2:4] == ["image", "rm"]:
                self.commands.append((command, kwargs))
                return subprocess.CompletedProcess(command, 125, "", "private provider output")
            return self.run(command, **kwargs)
        with patch.object(cleanup, "run_captured", side_effect=failure):
            result = cleanup.clean_podman_images(apply=True)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["issue"], "prune_result_uncertain")
        self.assertNotIn("private provider output", json.dumps(result))
        self.assertEqual(sum(command[2:4] == ["image", "rm"] for command, _ in self.commands), 1)

    def test_missing_engine_is_absent_and_invalid_arguments_fail_fast(self):
        with patch.object(cleanup.shutil, "which", return_value=None):
            result = cleanup.clean_podman_images()
        self.assertEqual(result["status"], "absent")
        with self.assertRaises(TypeError):
            cleanup.clean_podman_images(apply=1)


class PodmanProcessGuardTests(unittest.TestCase):
    def test_build_tool_defers_but_unrelated_unicode_name_does_not(self):
        entry = SimpleNamespace(name="123", path="/proc/123",
                                stat=Mock(return_value=SimpleNamespace(st_uid=42)))
        for name, expected in ((b"buildah\n", "deferred_active"), ("模型工具\n".encode(), "eligible")):
            with self.subTest(name=name), patch.object(cleanup.os, "scandir") as scan, \
                    patch.object(cleanup.time, "monotonic", return_value=1), \
                    patch("builtins.open", mock_open(read_data=name)):
                scan.return_value.__enter__.return_value = [entry]
                self.assertEqual(cleanup._process_activity(42)[0], expected)

    def test_exited_process_is_ignored_and_unreadable_process_defers(self):
        entry = SimpleNamespace(name="123", path="/proc/123", stat=Mock())
        with patch.object(cleanup.os, "scandir") as scan, \
                patch.object(cleanup.time, "monotonic", return_value=1):
            scan.return_value.__enter__.return_value = [entry]
            entry.stat.side_effect = FileNotFoundError()
            self.assertEqual(cleanup._process_activity(42), ("eligible", None))
            entry.stat.side_effect = PermissionError()
            with self.assertRaisesRegex(cleanup._Unknown, "process_inventory_incomplete"):
                cleanup._process_activity(42)

    def test_root_or_mismatched_privileges_are_refused_before_probing(self):
        for real, effective in ((0, 0), (42, 43)):
            with self.subTest(real=real, effective=effective), \
                    patch.object(cleanup.os, "getuid", return_value=real), \
                    patch.object(cleanup.os, "geteuid", return_value=effective), \
                    patch.object(cleanup, "run_captured") as run:
                result = cleanup.clean_podman_images(apply=True)
                self.assertEqual(result["issue"], "unsafe_account")
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
