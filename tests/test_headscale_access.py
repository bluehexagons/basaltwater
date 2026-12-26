"""Access presets: exact recognition, custom preservation and safe switching."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.headscale import access
from lib.headscale.admin import AdminError
from lib.headscale.server import ServerPaths


class AccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.paths = ServerPaths(root / "etc", root / "data", root / "private", root / "nginx", root / "socket")
        self.paths.etc.mkdir()
        self.paths.private.mkdir(mode=0o700)
        self.policy = self.paths.etc / "policy.hujson"
        self.policy.write_bytes(access.render_policy("shared"))
        self.policy.chmod(0o640)
        self.admin = SimpleNamespace(paths=self.paths, config={"policy": {"mode": "file", "path": str(self.policy)}})
        self.events = []

        @contextmanager
        def operation(paths, kind):
            self.events.append("begin")
            yield
            self.events.append("complete")

        for name, replacement in {
            "resource_lock": lambda *args: nullcontext(),
            "native": self.check,
            "runtime_operation": operation,
            "run": lambda command, **keywords: self.events.append("restart " + self.mode()),
            "health": lambda paths: self.events.append("health"),
        }.items():
            self.enterContext(patch.object(access, name, side_effect=replacement))
        write = access.write_bytes_atomic
        self.enterContext(patch.object(
            access, "write_bytes_atomic",
            side_effect=lambda path, content, *, mode, **owner: write(path, content, mode=mode)))

    def mode(self):
        return access.access_mode(self.policy.read_bytes())

    def check(self, command):
        self.assertEqual(["/usr/bin/headscale", "policy", "check", "--file"], command[:-1])
        self.assertNotEqual(str(self.policy), command[-1])
        self.events.append("check " + access.access_mode(Path(command[-1]).read_bytes()))

    def test_personal_devices_start_connections_and_machines_only_query_dns(self):
        rules = access.PRESETS["personal"]["acls"]
        self.assertEqual([(["autogroup:member"], ["*:*"]), (["*"], ["tag:dns:53"])],
                         [(rule["src"], rule["dst"]) for rule in rules])

    def test_switch_validates_before_mutation_and_is_idempotent(self):
        self.assertEqual({"mode": "shared"}, access.inspect_access(self.admin))
        self.assertEqual({"mode": "personal", "changed": True}, access.set_access(self.admin, "personal"))
        self.assertEqual(["check personal", "begin", "restart personal", "health", "complete"], self.events)
        self.events.clear()
        self.assertEqual({"mode": "personal", "changed": False}, access.set_access(self.admin, "personal"))
        self.assertEqual([], self.events)
        self.assertEqual([], [path for path in self.paths.private.iterdir()])

    def test_custom_policies_are_reported_and_never_replaced(self):
        for content in (b'// reviewed\n{"acls": []}', b'{"acls": []}', b"\xff", b"[]"):
            with self.subTest(content=content):
                self.policy.write_bytes(content)
                self.assertEqual({"mode": "custom"}, access.inspect_access(self.admin))
                self.assertEqual({"mode": "custom", "changed": False}, access.set_access(self.admin, "personal"))
                self.assertEqual(content, self.policy.read_bytes())
        self.assertEqual([], self.events)

    def test_rejected_candidate_leaves_the_live_policy_alone(self):
        with patch.object(access, "native", side_effect=RuntimeError("rejected")), self.assertRaises(RuntimeError):
            access.set_access(self.admin, "personal")
        self.assertEqual("shared", self.mode())
        self.assertEqual([], self.events)

    def test_failed_activation_restores_the_previous_policy_and_retains_the_marker(self):
        with patch.object(access, "health", side_effect=[RuntimeError("unhealthy"), None]), \
                self.assertRaisesRegex(RuntimeError, "unhealthy"):
            access.set_access(self.admin, "personal")
        self.assertEqual(["check personal", "begin", "restart personal", "restart shared"], self.events)
        self.assertEqual("shared", self.mode())

    def test_unknown_presets_and_unmanaged_policy_modes_are_refused(self):
        with self.assertRaisesRegex(AdminError, "Unknown"):
            access.set_access(self.admin, "open")
        self.admin.config = {"policy": {"mode": "database", "path": ""}}
        with self.assertRaisesRegex(AdminError, "file policy"):
            access.inspect_access(self.admin)
        self.assertEqual("shared", self.mode())


if __name__ == "__main__":
    unittest.main()
