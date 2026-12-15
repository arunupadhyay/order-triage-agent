import json
import os
import time
from urllib import response
import boto3
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Key
from pydantic import BaseModel, Field
from src.common.streaming import emit_progress
from boto3.dynamodb.conditions import Key
from typing import Literal
from pydantic import BaseModel, Field, ValidationError
from uuid import uuid4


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
LEASE_SECONDS = 120  # 2 minutes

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

def _get_existing_run(session_id: str, run_id: str) -> dict[str, Any] | None:
    resp = state_table.get_item(Key={"session_id": session_id, "run_id": run_id},ConsistentRead=True)
    return resp.get("Item")

def _load_prior_session_runs(session_id: str,current_run_id: str,limit: int = 5,) -> list[dict[str, Any]]:
    resp = state_table.query(
        KeyConditionExpression=Key("session_id").eq(session_id),
        Limit=limit + 1,
        ScanIndexForward=False,
    )
    prior_runs: list[dict[str, Any]] = []
    for item in resp.get("Items", []):
        if item.get("run_id") == current_run_id:
            continue
        if item.get("status") != "COMPLETED":
            continue
        triage = item.get("triage_result") or {}
        prior_runs.append(
            {
                "run_id": item.get("run_id"),
                "order_id": item.get("order_id"),
                "decision": triage.get("decision"),
                "category": triage.get("category"),
            }
        )
        if len(prior_runs) >= limit:
            break

    # Restore chronological order for Bedrock context
    prior_runs.reverse()
    return prior_runs

def _persist_completed_run(item: dict[str, Any],owner_token: str,) -> dict[str, Any]:

    response = state_table.update_item(
        Key={
            "session_id": item["session_id"],
            "run_id": item["run_id"],
        },
        UpdateExpression=(
            "SET #status = :completed, "
            "triage_result = :result, "
            "completed_at = :now, "
            "order_amount = :amount"
        ),
        ConditionExpression=(
            "#status = :in_progress "
            "AND owner_token = :owner"
        ),
        ExpressionAttributeNames={
            "#status": "status",
        },
        ExpressionAttributeValues={
            ":completed": "COMPLETED",
            ":now": int(time.time()),
            ":result": item["triage_result"],
            ":amount": item["order_amount"],
            ":owner": owner_token,
            ":in_progress": "IN_PROGRESS",
        },
        ReturnValues="ALL_NEW",
    )

    return response["Attributes"]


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
                "decision": r.get("decision"),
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

def _to_json_safe(value: Any) -> Any:
    """Convert DynamoDB Decimal values into standard JSON-serializable Python types."""
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {k: _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_json_safe(item) for item in value]
    return value

def _to_decimal(value: Any) -> Any:
    """Convert numeric values in nested structures to Decimal for DynamoDB."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, dict):
        return {k: _to_decimal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_decimal(item) for item in value]
    return value

def _claim_run(session_id: str,run_id: str,order_id: str,) -> dict[str, Any]:

    now = int(time.time())
    owner_token = str(uuid4())

    item = {
        "session_id": session_id,
        "run_id": run_id,
        "order_id": order_id,
        "status": "IN_PROGRESS",
        "owner_token": owner_token,
        "lease_until": now + LEASE_SECONDS,
        "created_at": now,
        "expires_at": now + TTL_SECONDS,
    }

    # First attempt: create a new claim.
    try:
        state_table.put_item(
            Item=item,
            ConditionExpression=(
                "attribute_not_exists(session_id) "
                "AND attribute_not_exists(run_id)"
            ),
        )

        return {
            "claimed": True,
            "owner_token": owner_token,
        }

    except ClientError as exc:
        error_code = (exc.response or {}).get(
            "Error", {}
        ).get("Code")

        if error_code != "ConditionalCheckFailedException":
            raise

    # A record already exists. Read its current state.
    existing = _get_existing_run(session_id, run_id)

    if existing is None:
        # The record may have expired or been deleted between operations.
        # Retry the claim on the next request.
        return {
            "claimed": False,
            "status": "RETRY",
        }

    if existing.get("status") == "COMPLETED":
        return {
            "claimed": False,
            "status": "COMPLETED",
            "record": existing,
        }

    now = int(time.time())

    # Allow reclaiming a previously failed run.
    if existing.get("status") == "FAILED":
        condition = "#status = :failed"
        values = {
            ":failed": "FAILED",
        }

    # Allow reclaiming an abandoned run after its lease expires.
    elif (
        existing.get("status") == "IN_PROGRESS"
        and int(existing.get("lease_until", 0)) <= now
    ):
        condition = (
            "#status = :in_progress "
            "AND lease_until = :old_lease"
        )
        values = {
            ":in_progress": "IN_PROGRESS",
            ":old_lease": existing["lease_until"],
        }

    else:
        return {
            "claimed": False,
            "status": "IN_PROGRESS",
            "lease_until": existing.get("lease_until"),
        }

    # Attempt atomic ownership transfer.
    try:
        state_table.update_item(
            Key={
                "session_id": session_id,
                "run_id": run_id,
            },
            UpdateExpression=(
                "SET owner_token = :owner, "
                "lease_until = :lease, "
                "updated_at = :now, "
                "#status = :new_status"
            ),
            ConditionExpression=condition,
            ExpressionAttributeNames={
                "#status": "status",
            },
            ExpressionAttributeValues={
                **values,
                ":owner": owner_token,
                ":lease": now + LEASE_SECONDS,
                ":now": now,
                ":new_status": "IN_PROGRESS",
            },
        )

        return {
            "claimed": True,
            "owner_token": owner_token,
        }

    except ClientError as exc:
        error_code = (exc.response or {}).get(
            "Error", {}
        ).get("Code")

        if error_code == "ConditionalCheckFailedException":
            # Another Lambda won the reclaim race.
            latest = _get_existing_run(session_id, run_id)

            if latest and latest.get("status") == "COMPLETED":
                return {
                    "claimed": False,
                    "status": "COMPLETED",
                    "record": latest,
                }

            return {
                "claimed": False,
                "status": "IN_PROGRESS",
                "lease_until": (
                    latest.get("lease_until") if latest else None
                ),
            }

        raise

def _delete_run_record(session_id: str, run_id: str) -> bool:
    """Delete a run record by (session_id, run_id) from DynamoDB.

    Returns True if deleted, or False if no matching item existed.
    """
    clean_session_id = str(session_id or "").strip()
    clean_run_id = str(run_id or "").strip()
    if not clean_session_id or not clean_run_id:
        raise ValueError("session_id and run_id are required")

    try:
        resp = state_table.delete_item(
            Key={"session_id": clean_session_id, "run_id": clean_run_id},
            ConditionExpression="attribute_exists(session_id) AND attribute_exists(run_id)",
            ReturnValues="ALL_OLD",
        )
        return "Attributes" in resp
    except ClientError as exc:
        error_code = (exc.response or {}).get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            return False
        raise

def _mark_run_failed(
    session_id: str,
    run_id: str,
    owner_token: str,   
    error_message: str,
) -> None:

    try:
        state_table.update_item(
            Key={
                "session_id": session_id,
                "run_id": run_id,
            },
            UpdateExpression=(
                "SET #status = :failed, "
                "error_message = :error, "
                "updated_at = :now"
            ),
            ConditionExpression=(
                "#status = :in_progress "
                "AND owner_token = :owner"
            ),
            ExpressionAttributeNames={
                "#status": "status",
            },
            ExpressionAttributeValues={
                ":failed": "FAILED",
                ":in_progress": "IN_PROGRESS",
                ":owner": owner_token,
                ":error": error_message[:500],
                ":now": int(time.time()),
            },
        )

    except ClientError as exc:
        code = (exc.response or {}).get(
            "Error", {}
        ).get("Code")

        if code != "ConditionalCheckFailedException":
            raise


def lambda_handler(
    event: dict[str, Any],
    context: Any,
) -> dict[str, Any]:

    session_id = str(event.get("session_id") or "").strip()
    run_id = str(event.get("run_id") or "").strip()
    order_id = str(event.get("order_id") or "").strip()
    issue_summary = str(event.get("issue_summary") or "").strip()
    order_amount = float(event.get("order_amount", 0.0))

    if not session_id or not run_id or not order_id:
        raise ValueError(
            "session_id, run_id, and order_id are required"
        )

    _emit_progress(
        session_id=session_id,
        run_id=run_id,
        step="init_triage",
        message="Starting order triage",
    )

    # 1. Acquire ownership before invoking Bedrock.
    claim = _claim_run(
        session_id=session_id,
        run_id=run_id,
        order_id=order_id,
    )

    # 2. Return previously completed result.
    if claim.get("status") == "COMPLETED":
        existing = claim["record"]

        return {
            "statusCode": 200,
            "run_id": run_id,
            "session_id": session_id,
            "order_id": existing.get("order_id", order_id),
            "status": "cached_completed",
            "triage_result": _to_json_safe(
                existing.get("triage_result")
            ),
        }

    # 3. Another Lambda owns this run, or a retry is needed.
    if not claim.get("claimed"):
        return {
            "statusCode": 202,
            "run_id": run_id,
            "session_id": session_id,
            "order_id": order_id,
            "status": claim.get("status", "IN_PROGRESS"),
            "message": "Run is already being processed or needs retry.",
            "lease_until": claim.get("lease_until"),
        }

    owner_token = claim["owner_token"]

    try:
        # 4. Load previous completed session history.
        prior_runs = _load_prior_session_runs(
            session_id=session_id,
            current_run_id=run_id,
        )

        # 5. Invoke Bedrock.
        _emit_progress(
            session_id=session_id,
            run_id=run_id,
            step="bedrock_inference",
            message="Invoking Bedrock for order triage",
        )

        triage_result = _invoke_bedrock_triage(
            order_id=order_id,
            issue_summary=issue_summary,
            order_amount=order_amount,
            prior_runs=prior_runs,
        )

        now_epoch = int(time.time())

        record = {
            "session_id": session_id,
            "run_id": run_id,
            "order_id": order_id,
            "order_amount": Decimal(str(order_amount)),
            "status": "COMPLETED",
            "triage_result": _to_decimal(triage_result),
            "created_at": now_epoch,
            "expires_at": now_epoch + TTL_SECONDS,
        }

        # 6. Complete only if this Lambda still owns the claim.
        persisted = _persist_completed_run(
            record,
            owner_token,
        )

        _emit_progress(
            session_id=session_id,
            run_id=run_id,
            step="completed",
            message="Order triage completed successfully",
        )

        return {
            "statusCode": 200,
            "run_id": run_id,
            "session_id": session_id,
            "order_id": order_id,
            "status": "completed",
            "triage_result": _to_json_safe(
                persisted.get("triage_result")
            ),
        }

    except Exception as exc:
        # Mark FAILED only if this execution still owns the claim.
        _mark_run_failed(
            session_id=session_id,
            run_id=run_id,
            owner_token=owner_token,
            error_message=str(exc),
        )

        raise