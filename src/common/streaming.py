import json
from collections.abc import Callable
from typing import Any
from src.common.schemas import StreamEvent

EventSender = Callable[[str, str], None]


def stdout_sender(_session_id: str, payload: str) -> None:
    print(payload, flush=True)


def emit_event(*,event_type: Any,run_id: str,session_id: str,message: str,step: str | None = None,sender: EventSender = stdout_sender,) -> StreamEvent:
    event = StreamEvent(type=event_type,run_id=run_id,session_id=session_id,message=message,step=step,)
    payload = event.model_dump_json()
    try:
        sender(session_id, payload)
    except Exception as exc:
        # In production, stale WebSocket connections or transient delivery issues
        # should be logged/cleaned up rather than aborting a workflow step.
        if exc.__class__.__name__ != "GoneException":
            raise
    return event


def emit_progress(
    *,
    run_id: str,
    session_id: str,
    message: str,
    step: str | None = None,
    sender: EventSender = stdout_sender,
) -> StreamEvent:
    return emit_event(
        event_type="progress",
        run_id=run_id,
        session_id=session_id,
        message=message,
        step=step,
        sender=sender,
    )