"""Regression guard for public symbols exported by worker.replay."""

import worker.replay as replay_mod


def test_worker_replay_public_exports() -> None:
    expected = (
        "ReplayIntegrityError",
        "ReplayMismatchError",
        "ReplayReport",
        "verify_stream_integrity",
        "RecordedLLM",
        "replay_run",
    )
    for name in expected:
        assert hasattr(replay_mod, name), f"worker.replay missing {name}"
