import json

import pytest
from pydantic import ValidationError
from src.common.streaming import emit_event, emit_progress


def test_emit_progress_writes_valid_json(capsys) -> None:
    event = emit_progress(
        run_id="run-101",
        session_id="sess-202",
        message="Checking order status...",
        step="get_order",
    )
    captured = capsys.readouterr()
    parsed = json.loads(captured.out.strip())

    assert event.type == "progress"
    assert parsed["run_id"] == "run-101"
    assert parsed["session_id"] == "sess-202"
    assert parsed["step"] == "get_order"
    assert parsed["message"] == "Checking order status..."


def test_emit_progress_ignores_gone_exception() -> None:
    class GoneException(Exception):
        pass

    def failing_sender(_session_id: str, _payload: str) -> None:
        raise GoneException("410 Gone")

    event = emit_progress(
        run_id="run-101",
        session_id="sess-202",
        message="Verifying return window...",
        sender=failing_sender,
    )
    assert event.message == "Verifying return window..."


def test_emit_event_rejects_invalid_type() -> None:
    with pytest.raises(ValidationError):
        emit_event(
            event_type="unknown_type",
            run_id="run-101",
            session_id="sess-202",
            message="Bad event",
        )
