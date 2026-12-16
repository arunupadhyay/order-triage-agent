from pydantic import ValidationError
import pytest

from src.common.schemas import StreamEvent
from src.common.streaming import emit_event, emit_progress, stdout_sender


def test_stdout_sender_prints_payload(capsys: pytest.CaptureFixture[str]) -> None:
    stdout_sender("sess-1", '{"type":"progress"}')
    captured = capsys.readouterr()
    assert '{"type":"progress"}' in captured.out


def test_emit_progress_uses_custom_sender() -> None:
    delivered: list[tuple[str, str]] = []

    def capture_sender(session_id: str, payload: str) -> None:
        delivered.append((session_id, payload))

    event = emit_progress(
        run_id="run-1",
        session_id="sess-1",
        message="Checking order details",
        step="tool_lookup",
        sender=capture_sender,
    )

    assert isinstance(event, StreamEvent)
    assert event.session_id == "sess-1"
    assert event.run_id == "run-1"
    assert delivered == [("sess-1", event.model_dump_json())]


def test_emit_event_swallows_gone_exception_and_reraises_others() -> None:
    class GoneException(Exception):
        pass

    def stale_sender(_session_id: str, _payload: str) -> None:
        raise GoneException("Client disconnected")

    event = emit_event(
        event_type="progress",
        run_id="run-2",
        session_id="sess-2",
        message="Streaming update",
        step="bedrock_inference",
        sender=stale_sender,
    )
    assert event.run_id == "run-2"

    def failing_sender(_session_id: str, _payload: str) -> None:
        raise RuntimeError("Transport failure")

    with pytest.raises(RuntimeError, match="Transport failure"):
        emit_event(
            event_type="progress",
            run_id="run-2",
            session_id="sess-2",
            message="Streaming update",
            sender=failing_sender,
        )


def test_emit_event_rejects_invalid_stream_event() -> None:
    with pytest.raises(ValidationError):
        emit_event(
            event_type="not_a_valid_event_type",
            run_id="",
            session_id="",
            message="",
        )