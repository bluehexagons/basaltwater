"""Tests for managed setup audit-window tracking."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from lib.operation_state import OperationRecord
from lib import security_activity


class TestSecurityActivity(unittest.TestCase):
    def setUp(self) -> None:
        lock_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("lib.concurrency._lock_root", return_value=lock_root))

    def _record(self) -> OperationRecord:
        started = datetime.now(timezone.utc) - timedelta(minutes=5)
        return OperationRecord(
            schema_version=1,
            operation_id="setup-1",
            operation_type="target_setup",
            resource="server_lite",
            phase="applying",
            status="in_progress",
            started_at=started.isoformat(),
            updated_at=started.isoformat(),
            context={},
        )

    def test_completed_setup_advances_only_the_audit_cursor(self) -> None:
        now = datetime.now()
        with tempfile.TemporaryDirectory() as directory, patch.object(
            security_activity,
            "SETUP_ACTIVITY_FILE",
            os.path.join(directory, "activity.json"),
        ):
            record = self._record()
            security_activity.record_setup_activity(record, "in_progress")
            security_activity.record_setup_activity(record, "succeeded")

            windows = security_activity.managed_setup_audit_windows(
                now - timedelta(minutes=15),
                datetime.now(),
            )

        self.assertEqual(len(windows), 1)
        window = windows[0]
        self.assertLessEqual(window[0], window[1])
        self.assertGreater(window[1], now - timedelta(seconds=1))

    def test_old_or_untrusted_activity_does_not_suppress_audit_events(self) -> None:
        now = datetime.now()
        with tempfile.TemporaryDirectory() as directory:
            activity_path = os.path.join(directory, "activity.json")
            with open(activity_path, "w", encoding="utf-8") as file_obj:
                json.dump(
                    {
                        "schema_version": 1,
                        "operation_id": "old",
                        "operation_type": "target_setup",
                        "status": "succeeded",
                        "started_at": (now - timedelta(days=2)).isoformat(),
                        "finished_at": (now - timedelta(days=2)).isoformat(),
                    },
                    file_obj,
                )
            with patch.object(security_activity, "SETUP_ACTIVITY_FILE", activity_path):
                self.assertEqual(
                    security_activity.managed_setup_audit_windows(
                        now - timedelta(minutes=15), now
                    ), []
                )
                os.unlink(activity_path)
                os.symlink("missing", activity_path)
                self.assertEqual(
                    security_activity.managed_setup_audit_windows(
                        now - timedelta(minutes=15), now
                    ), []
                )

    def test_repeated_setups_keep_separate_windows_and_second_precision(self) -> None:
        from dataclasses import replace

        now = datetime(2026, 10, 4, 18)
        with tempfile.TemporaryDirectory() as directory, patch.object(
            security_activity, "SETUP_ACTIVITY_FILE", os.path.join(directory, "activity.json"),
        ), patch.object(security_activity, "_timestamp", side_effect=[
            "2026-10-04T13:00:00.500000", "2026-10-04T13:10:00.500000",
            "2026-10-04T16:00:00.500000", "2026-10-04T16:10:00.500000",
        ]):
            first = self._record()
            security_activity.record_setup_activity(first, "in_progress")
            security_activity.record_setup_activity(first, "succeeded")
            second = replace(first, operation_id="setup-2")
            security_activity.record_setup_activity(second, "in_progress")
            security_activity.record_setup_activity(second, "failed")
            windows = security_activity.managed_setup_audit_windows(now - timedelta(days=1), now)
        self.assertEqual(windows, [
            (datetime(2026, 10, 4, 13), datetime(2026, 10, 4, 13, 10, 1)),
            (datetime(2026, 10, 4, 16), datetime(2026, 10, 4, 16, 10, 1)),
        ])

    def test_managed_maintenance_activity_records_bounded_apt_window(self) -> None:
        now = datetime.now()
        with tempfile.TemporaryDirectory() as directory, patch.object(
            security_activity,
            "MAINTENANCE_ACTIVITY_FILE",
            os.path.join(directory, "maintenance.json"),
        ):
            with security_activity.managed_maintenance_activity("apt_update", operation_id="apt-1"):
                active = security_activity.managed_maintenance_audit_windows(
                    now - timedelta(minutes=15), datetime.now()
                )
            finished = security_activity.managed_maintenance_audit_windows(
                now - timedelta(minutes=15), datetime.now()
            )
            self.assertEqual(len(active), 1)
            self.assertEqual(len(finished), 1)
            self.assertLessEqual(finished[0][0], finished[0][1])

    def test_maintenance_history_retains_windows_beyond_four_hour_duration_limit(self) -> None:
        now = datetime(2026, 12, 24, 14, 0, 0)
        with tempfile.TemporaryDirectory() as directory, patch.object(
            security_activity,
            "MAINTENANCE_ACTIVITY_FILE",
            os.path.join(directory, "maintenance.json"),
        ), patch.object(security_activity, "_timestamp", side_effect=[
            "2026-12-15T06:00:00", "2026-12-15T06:05:00",  # 9 days old -> evicted
            "2026-12-24T06:00:00", "2026-12-24T06:10:00",  # 8 hours ago -> retained
            "2026-12-24T13:30:00", "2026-12-24T13:35:00",  # recent cleanup -> current
        ]):
            with security_activity.managed_maintenance_activity("apt_update", operation_id="apt-old"):
                pass
            with security_activity.managed_maintenance_activity("apt_update", operation_id="apt-morning"):
                pass
            with security_activity.managed_maintenance_activity("apt_cleanup", operation_id="apt-cleanup"):
                pass
            windows = security_activity.managed_maintenance_audit_windows(
                now - timedelta(hours=24), now
            )

        self.assertEqual(windows, [
            (datetime(2026, 12, 24, 6, 0, 0), datetime(2026, 12, 24, 6, 10, 1)),
            (datetime(2026, 12, 24, 13, 30, 0), datetime(2026, 12, 24, 13, 35, 1)),
        ])

    def test_overlapping_maintenance_jobs_close_their_own_windows(self) -> None:
        now = datetime(2026, 12, 24, 14)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(security_activity, "MAINTENANCE_ACTIVITY_FILE", os.path.join(directory, "maintenance.json")),
            patch.object(security_activity, "_timestamp", side_effect=[
                "2026-12-24T10:00:00", "2026-12-24T10:10:00",
                "2026-12-24T10:20:00", "2026-12-24T10:30:00",
            ]),
        ):
            security_activity.record_maintenance_activity("update", "apt_update", "in_progress")
            security_activity.record_maintenance_activity("cleanup", "apt_cleanup", "in_progress")
            security_activity.record_maintenance_activity("update", "apt_update", "succeeded")
            security_activity.record_maintenance_activity("cleanup", "apt_cleanup", "failed")
            windows = security_activity.managed_maintenance_audit_windows(now - timedelta(days=1), now)

        self.assertEqual(sorted(windows), [
            (datetime(2026, 12, 24, 10), datetime(2026, 12, 24, 10, 20, 1)),
            (datetime(2026, 12, 24, 10, 10), datetime(2026, 12, 24, 10, 30, 1)),
        ])

    def test_audit_record_has_unset_auid_fails_closed(self) -> None:
        self.assertTrue(security_activity.audit_record_has_unset_auid(
            'type=SYSCALL msg=audit(12/24/26 06:29:53.100:1): syscall=openat auid=unset uid=root exe="/usr/bin/dpkg"\n'
        ))
        self.assertTrue(security_activity.audit_record_has_unset_auid(
            'type=SYSCALL msg=audit(12/24/26 06:29:53.100:1): syscall=openat auid=4294967295 uid=0 exe="/usr/bin/dpkg"\n'
        ))
        self.assertFalse(security_activity.audit_record_has_unset_auid(
            'type=SYSCALL msg=audit(12/24/26 06:29:53.100:1): syscall=openat auid=1000 uid=root exe="/usr/bin/visudo"\n'
        ))
        self.assertFalse(security_activity.audit_record_has_unset_auid(
            'type=PATH msg=audit(12/24/26 06:29:53.100:1): name="/etc/sudoers"\n'
        ))

    def test_routine_kernel_module_autoload_distinguishes_benign_from_suspicious(self) -> None:
        for module in ("loop", "inet_diag", "tcp_diag", "nft_limit", "xt_recent", "nf_log_syslog", "xt_LOG"):
            record = (
                f'type=KERN_MODULE msg=audit(1766400000.100:1): name="{module}"\n'
                'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
                'success=yes auid=unset uid=root exe="/usr/bin/kmod"\n'
            )
            with self.subTest(routine=module):
                self.assertTrue(security_activity.is_routine_kernel_module_autoload(record))

        suspicious_cases = (
            # Interactive user load of an otherwise routine module
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="loop"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
            'success=yes auid=1000 uid=root exe="/usr/bin/kmod"\n',
            # Failed module load
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="loop"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
            'success=no auid=unset uid=root exe="/usr/bin/kmod"\n',
            # init_module (raw memory load) or delete_module
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="loop"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=init_module '
            'success=yes auid=unset uid=root exe="/usr/bin/kmod"\n',
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="loop"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=delete_module '
            'success=yes auid=unset uid=root exe="/usr/bin/kmod"\n',
            # Non-kmod binary
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="loop"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
            'success=yes auid=unset uid=root exe="/tmp/loader"\n',
            # Unrecognized or tunnel module
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="custom_lkm"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
            'success=yes auid=unset uid=root exe="/usr/bin/kmod"\n',
            'type=KERN_MODULE msg=audit(1766400000.100:1): name="tun"\n'
            'type=SYSCALL msg=audit(1766400000.100:1): syscall=finit_module '
            'success=yes auid=unset uid=root exe="/usr/bin/kmod"\n',
        )
        for index, record in enumerate(suspicious_cases):
            with self.subTest(suspicious=index):
                self.assertFalse(security_activity.is_routine_kernel_module_autoload(record))


if __name__ == "__main__":
    unittest.main()
