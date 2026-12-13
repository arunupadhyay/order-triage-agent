from typing import Any

from pydantic import BaseModel, Field

from src.common.streaming import emit_progress


class TriageRequest(BaseModel):
    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    order_id: str = Field(min_length=1)


def lambda_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    req = TriageRequest.model_validate(event)
    emit_progress(
        run_id=req.run_id,
        session_id=req.session_id,
        message=f"Starting triage for order {req.order_id}...",
        step="init_triage",
    )
    return {
        "statusCode": 200,
        "run_id": req.run_id,
        "session_id": req.session_id,
        "order_id": req.order_id,
        "status": "progress_emitted",
    }