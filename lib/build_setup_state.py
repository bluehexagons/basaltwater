"""Controller-side guard for a target's unfinished selected-build setup."""

from __future__ import annotations

import hashlib
import os

from lib.workspace import normalize_workspace_dir


class BuildSetupRecoveryRequired(ValueError):
    """An unfinished controller setup must be inspected before another attempt."""

    def __init__(self, journal_path: str, *, phase: str | None = None, failure: str | None = None) -> None:
        self.journal_path = journal_path
        self.phase, self.failure = phase, failure
        if phase == "delivering" and (failure == "staging_interrupted"
                                      or failure is not None and failure.startswith("target_stage_")):
            super().__init__(
                f"Remote-build setup stopped during staging (failure={failure}). "
                "Rerun the original setup command with --retry-build-setup to verify and reuse the "
                f"original reservations and artifacts. Preserve the recorded setup at {journal_path}."
            )
            return
        if phase == "delivering" and failure in {"build_failed", "submission_unconfirmed"}:
            guidance = ("After fixing the failed build, rerun the original setup command with --retry-build-setup."
                        if failure == "build_failed" else
                        "Rerun the original setup command with --retry-build-setup. "
                        "Basaltwater will check that the builder retained neither the job nor its input "
                        "and that the target has not started activation.")
            super().__init__(
                f"Remote-build setup stopped (phase={phase}, failure={failure}). {guidance} "
                f"Basaltwater uses the recorded setup at {journal_path} to verify that delivery can restart."
            )
            return
        super().__init__(
            f"Remote-build setup needs reconciliation (phase={phase or 'retained'}, "
            f"failure={failure or 'unfinished_operation'}); preserve {journal_path} and its "
            "attempt directory, pinned sources, prepared inputs and delivery receipts. "
            "Inspect the recorded request/operation IDs and target setup/enrollment "
            "markers before explicit recovery. Do not retry with replacement IDs."
        )


def build_setup_journal_path(host: str, *, workspace: str | None = None) -> str:
    host_hash = hashlib.sha256(host.lower().rstrip(".").encode()).hexdigest()
    return os.path.join(normalize_workspace_dir(workspace), "build-setups", host_hash, "setup.json")


def require_no_pending_build_setup(host: str, *, workspace: str | None = None) -> str:
    """Return the journal path if absent, without creating controller state."""
    journal = build_setup_journal_path(host, workspace=workspace)
    try:
        os.lstat(journal)
    except FileNotFoundError:
        return journal
    except OSError as exc:
        raise BuildSetupRecoveryRequired(journal, failure="journal_unreadable") from exc
    from lib.build_setup_recovery import retained_delivery_retry_reason

    failure = retained_delivery_retry_reason(journal)
    raise BuildSetupRecoveryRequired(journal, phase="delivering" if failure else None, failure=failure)
