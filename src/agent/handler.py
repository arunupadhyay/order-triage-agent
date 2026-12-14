import json
import os
import time
from urllib import response
import boto3
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from pydantic import BaseModel, Field
from src.common.streaming import emit_progress
from boto3.dynamodb.conditions import Key

from typing import Literal
from pydantic import BaseModel, Field, ValidationError

TriageDecisionType = Literal[
    "AUTO_APPROVE_REFUND",
    "REPLACEMENT_OFFERED",
    "REQUEST_EVIDENCE",
    "ESCALATE_TO_HUMAN",
]

class TriageDecision(BaseModel):
    decision: TriageDecisionType
    category: str = Field(min_length=1, max_length=100)
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(min_length=1, max_length=1000)
    next_action: str = Field(min_length=1, max_length=500)


class TriageRequest(BaseModel):
    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    order_id: str = Field(min_length=1)

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
STATE_TABLE_NAME = os.environ["STATE_TABLE_NAME"]
BEDROCK_MODEL_ID = os.getenv(
    "BEDROCK_MODEL_ID", "anthropic.claude-3-haiku-20240307-v1:0"
)
TTL_SECONDS = 30 * 24 * 60 * 60  # 30 days

dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
state_table = dynamodb.Table(STATE_TABLE_NAME)
bedrock = boto3.client("bedrock-runtime", region_name=AWS_REGION)

SYSTEM_PROMPT = """You are an Order Support & Refund Triage AI Agent.
Analyze the customer's order details and issue description, then return ONLY valid JSON with these exact keys:
- "decision": one of ["AUTO_APPROVE_REFUND", "REPLACEMENT_OFFERED", "REQUEST_EVIDENCE", "ESCALATE_TO_HUMAN"]
- "category": one of ["DAMAGED_ITEM", "LATE_DELIVERY", "WRONG_ITEM", "CANCEL_REQUEST", "BILLING_DISPUTE", "OTHER"]
- "confidence": float between 0.0 and 1.0
- "reason": concise 1-2 sentence explanation of the policy decision
- "next_action": concrete next step for the system or support specialist

Policy guidelines:
- Damaged or wrong items under $100 with clear description -> AUTO_APPROVE_REFUND or REPLACEMENT_OFFERED.
- High-value items (> $250), repeat refund claims in the same session, or ambiguous claims -> REQUEST_EVIDENCE or ESCALATE_TO_HUMAN.
- Do not include markdown fences or extra commentary outside the JSON object."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _emit_progress(run_id: str, session_id: str, step: str, message: str) -> None:
    print(
        json.dumps(
            {
                "type": "progress",
                "run_id": run_id,
                "session_id": session_id,
                "step": step,
                "message": message,
                "timestamp": _now_iso(),
            }
        ),
        flush=True,
    )


def _to_dynamo(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    return value


def _from_dynamo(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {k: _from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_dynamo(v) for v in value]
    return value


def _get_session_history(session_id: str) -> list[dict[str, Any]]:
    resp = state_table.query(
        KeyConditionExpression=Key("session_id").eq(session_id),
        Limit=10,
        ScanIndexForward=True,
    )
    return [_from_dynamo(item) for item in resp.get("Items", [])]


def _invoke_bedrock_triage(
    order_id: str,
    issue_summary: str,
    order_amount: float,
    prior_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    user_payload = {
        "order_id": order_id,
        "order_amount_usd": order_amount,
        "issue_summary": issue_summary,
        "prior_session_runs": [
            {
                "run_id": r.get("run_id"),
                "order_id": r.get("order_id"),
                "decision": r.get("triage_result", {}).get("decision"),
            }
            for r in prior_runs
        ],
    }

    response = bedrock.converse(
        modelId=BEDROCK_MODEL_ID,
        system=[{"text": SYSTEM_PROMPT}],
        messages=[
            {
                "role": "user",
                "content": [{"text": json.dumps(user_payload)}],
            }
        ],
        inferenceConfig={
            "maxTokens": 300,
            "temperature": 0.1,
        },
    )

    raw_text = response["output"]["message"]["content"][0]["text"].strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`").removeprefix("json").strip()

    parsed_triage = json.loads(raw_text)

    try:
        validated_triage = TriageDecision.model_validate(parsed_triage)
    except ValidationError as exc:
        raise ValueError(f"Invalid Bedrock triage response schema: {exc}") from exc

    return validated_triage.model_dump()


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    run_id = event.get("run_id", "run-unknown")
    session_id = event.get("session_id", "sess-unknown")
    order_id = event.get("order_id", "ORD-UNKNOWN")
    issue_summary = event.get(
        "issue_summary", "Customer reported item arrived damaged."
    )
    order_amount = float(event.get("order_amount", 49.99))


    _emit_progress(
        run_id,
        session_id,
        "init_triage",
        f"Starting triage for order {order_id}...",
    )

    # 1. Check idempotency for exact (session_id, run_id)
    existing = state_table.get_item(
        Key={"session_id": session_id, "run_id": run_id}
    ).get("Item")
    if existing and existing.get("status") == "COMPLETED":
        clean_existing = _from_dynamo(existing)
        return {
            "statusCode": 200,
            "run_id": run_id,
            "session_id": session_id,
            "order_id": order_id,
            "status": "cached_completed",
            "triage_result": clean_existing["triage_result"],
        }

    # 2. Load prior runs in this session for multi-turn / repeat-claim context
    prior_runs = _get_session_history(session_id)
    _emit_progress(
        run_id,
        session_id,
        "state_loaded",
        f"Loaded {len(prior_runs)} prior run(s) for session {session_id}.",
    )

    # 3. Call Amazon Bedrock for triage decision
    triage_result = _invoke_bedrock_triage(
        order_id=order_id,
        issue_summary=issue_summary,
        order_amount=order_amount,
        prior_runs=prior_runs,
    )

    _emit_progress(
        run_id,
        session_id,
        "bedrock_completed",
        f"Bedrock classified order {order_id} as {triage_result.get('decision')}.",
    )

    # 4. Persist final run state in DynamoDB
    now_epoch = int(time.time())
    item = _to_dynamo(
        {
            "session_id": session_id,
            "run_id": run_id,
            "order_id": order_id,
            "order_amount": order_amount,
            "issue_summary": issue_summary,
            "status": "COMPLETED",
            "triage_result": triage_result,
            "updated_at": _now_iso(),
            "expires_at": now_epoch + TTL_SECONDS,
        }
    )
    state_table.put_item(Item=item)

    return {
        "statusCode": 200,
        "run_id": run_id,
        "session_id": session_id,
        "order_id": order_id,
        "status": "completed",
        "triage_result": triage_result,
    }