"""Repeated operational failures back off without erasing completed cadence."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sync.service_tools import storage_ops as ops


class StorageRetryTests(unittest.TestCase):
    def test_retry_delays_grow_and_cap_without_changing_completion(self):
        state = {'job': 1.0}
        with patch.object(ops.time, 'time', return_value=1_000_000.0) as clock:
            for delay in (3600, 7200, 14400, 28800, 57600, 86400, 86400):
                ops.record_attempt(state, 'job', False)
                self.assertEqual(ops.retry_delay_remaining(state, 'job'), delay)
                self.assertFalse(ops.is_operation_due(state, 'job', 'hourly'))
                self.assertEqual(state['job'], 1.0)
                clock.return_value += delay
                self.assertTrue(ops.is_operation_due(state, 'job', 'hourly'))
            ops.record_attempt(state, 'job', True)
        self.assertNotIn('_attempts', state)

    def test_corrupt_or_clock_reversed_retry_does_not_stall_forever(self):
        with patch.object(ops.time, 'time', return_value=10000):
            for value in ([], {'job': []}, {'job': {'failed_at': 20000, 'retry_after': 22000}},
                          {'job': {'failed_at': 1, 'retry_after': float('inf')}},
                          {'job': {'failed_at': 1, 'retry_after': 1_000_000}}):
                self.assertEqual(ops.retry_delay_remaining({'_attempts': value}, 'job'), 0)

    def test_path_pairs_with_colons_have_independent_cadence_and_retries(self):
        with patch.object(ops.time, 'time', return_value=1_000_000.0):
            for key in (ops.get_sync_op_id, ops.get_scrub_op_id, ops.get_parity_op_id):
                with self.subTest(operation=key.__name__):
                    first = key('/data:/archive', '/backup')
                    second = key('/data', '/archive:/backup')
                    history = {first: 999_999.0}
                    ops.record_attempt(history, first, False)
                    self.assertFalse(ops.is_operation_due(history, first, 'daily'))
                    self.assertTrue(ops.is_operation_due(history, second, 'daily'))

    def test_full_scrub_retries_ahead_of_schedule_without_fast_parity(self):
        op_id = 'scrub:/data:.db'
        state = {op_id: 999_999.0}
        config = {'scrub_specs': [['/data', '.db', '10%', 'weekly']]}
        with (
            patch.object(ops.time, 'time', return_value=1_000_000.0) as clock,
            patch.object(ops, 'load_setup_config', return_value=config),
            patch.object(ops, 'load_paused', return_value=set()),
            patch.object(ops, 'require_no_setup_recovery'),
            patch.object(ops, 'load_last_run', return_value=state),
            patch.object(ops, 'save_last_run') as save,
            patch.object(ops, 'parse_notification_args', return_value=[]),
            patch.object(ops, 'get_service_logger'),
            patch.object(ops, 'run_scrub', return_value=(True, 'completed', True)) as scrub,
        ):
            ops.record_attempt(state, op_id, False)
            result = ops.execute_storage_operations()
            scrub.assert_not_called()
            self.assertEqual(result['scrubs'], [])
            self.assertEqual(result['parity_updates'], [])

            clock.return_value += 3600
            result = ops.execute_storage_operations()
        scrub.assert_called_once()
        self.assertTrue(scrub.call_args.kwargs['verify'])
        self.assertTrue(result['scrubs'][0]['completed'])
        self.assertEqual(result['parity_updates'], [])
        saved = save.call_args.args[0]
        self.assertEqual(saved[op_id], clock.return_value)
        self.assertNotIn('_attempts', saved)
