import json
import os
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
import pytest

# Ensure module-level os.environ["STATE_TABLE_NAME"] succeeds during import
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("STATE_TABLE_NAME", "order-triage-agent-dev-state")

from src.agent import handler


class FakeTable:
    """In-memory fake for boto3 DynamoDB Table supporting get_item, query, and put_item."""

    def __init__(self, initial_items: list[dict[str, Any]] | None = None) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.query_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

        for item in initial_items or []:
            key = (item["session_id"], item["run_id"])
            self.items[key] = item

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        self.get_calls.append(Key)
        item = self.items.get((Key["session_id"], Key["run_id"]))
        return {"Item": item} if item is not None else {}

    def query(
        self,
        KeyConditionExpression: Any,
        Limit: int = 10,
        ScanIndexForward: bool = True,
    ) -> dict[str, Any]:
        self.query_calls.append(
            {
                "KeyConditionExpression": KeyConditionExpression,
                "Limit": Limit,
                "ScanIndexForward": ScanIndexForward,
            }
        )
        # Extract target session_id from boto3 KeyConditionExpression values
        target_session_id = KeyConditionExpression._values[1]
        matched = [
            item
            for (sid, _), item in self.items.items()
            if sid == target_session_id
        ]
        matched.sort(key=lambda x: x["run_id"], reverse=not ScanIndexForward)
        return {"Items": matched[:Limit]}

    def put_item(self, Item: dict[str, Any]) -> dict[str, Any]:
        self.put_calls.append(Item)
        self.items[(Item["session_id"], Item["run_id"])] = Item
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}


def _make_bedrock_response(text_payload: str) -> dict[str, Any]:
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"text": text_payload}],
            }
        }
    }


def test_idempotency_returns_cached_without_calling_bedrock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached_triage = {
        "decision": "AUTO_APPROVE_REFUND",
        "category": "DAMAGED_ITEM",
        "confidence": Decimal("0.95"),
        "reason": "Damaged item under threshold.",
        "next_action": "Issue full refund.",
    }
    fake_table = FakeTable(
        initial_items=[
            {
                "session_id": "sess-1",
                "run_id": "run-1",
                "order_id": "ORD-100",
                "status": "COMPLETED",
                "triage_result": cached_triage,
            }
        ]
    )
    fake_bedrock = MagicMock()

    monkeypatch.setattr(handler, "state_table", fake_table)
    monkeypatch.setattr(handler, "bedrock", fake_bedrock)

    event = {
        "run_id": "run-1",
        "session_id": "sess-1",
        "order_id": "ORD-100",
        "order_amount": 35.0,
        "issue_summary": "Arrived cracked.",
    }
    result = handler.lambda_handler(event, context=None)

    assert result["statusCode"] == 200
    assert result["status"] == "cached_completed"
    assert result["triage_result"]["decision"] == "AUTO_APPROVE_REFUND"
    assert result["triage_result"]["confidence"] == 0.95
    fake_bedrock.converse.assert_not_called()
    assert len(fake_table.put_calls) == 0


def test_session_history_loaded_and_passed_to_bedrock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_table = FakeTable(
        initial_items=[
            {
                "session_id": "sess-multi",
                "run_id": "run-001",
                "order_id": "ORD-501",
                "status": "COMPLETED",
                "triage_result": {"decision": "REPLACEMENT_OFFERED"},
            }
        ]
    )
    model_reply = json.dumps(
        {
            "decision": "ESCALATE_TO_HUMAN",
            "category": "DAMAGED_ITEM",
            "confidence": 0.88,
            "reason": "Repeat claim in the same session requires specialist review.",
            "next_action": "Route ticket to senior support queue.",
        }
    )
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = _make_bedrock_response(model_reply)

    monkeypatch.setattr(handler, "state_table", fake_table)
    monkeypatch.setattr(handler, "bedrock", fake_bedrock)

    event = {
        "run_id": "run-002",
        "session_id": "sess-multi",
        "order_id": "ORD-502",
        "order_amount": 80.0,
        "issue_summary": "Second damaged item in this session.",
    }
    result = handler.lambda_handler(event, context=None)

    assert result["statusCode"] == 200
    assert result["status"] == "completed"
    assert result["triage_result"]["decision"] == "ESCALATE_TO_HUMAN"
    assert len(fake_table.query_calls) == 1

    # Verify prior_session_runs was included in the prompt sent to Bedrock Converse
    converse_kwargs = fake_bedrock.converse.call_args.kwargs
    user_message_text = converse_kwargs["messages"][0]["content"][0]["text"]
    parsed_user_payload = json.loads(user_message_text)
    assert len(parsed_user_payload["prior_session_runs"]) == 1
    assert parsed_user_payload["prior_session_runs"][0]["run_id"] == "run-001"
    assert (
        parsed_user_payload["prior_session_runs"][0]["decision"]
        == "REPLACEMENT_OFFERED"
    )


def test_bedrock_converse_parses_markdown_fenced_json_and_persists_to_dynamodb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_table = FakeTable()
    fenced_reply = """```json
{
  "decision": "REQUEST_EVIDENCE",
  "category": "WRONG_ITEM",
  "confidence": 0.91,
  "reason": "High-value order reported as wrong item.",
  "next_action": "Request photo of item and packing slip."
}
```"""
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = _make_bedrock_response(fenced_reply)

    monkeypatch.setattr(handler, "state_table", fake_table)
    monkeypatch.setattr(handler, "bedrock", fake_bedrock)
    monkeypatch.setattr(handler.time, "time", lambda: 1_800_000_000)

    event = {
        "run_id": "run-300",
        "session_id": "sess-300",
        "order_id": "ORD-300",
        "order_amount": 299.99,
        "issue_summary": "Received wrong model.",
    }
    result = handler.lambda_handler(event, context=None)

    assert result["statusCode"] == 200
    assert result["status"] == "completed"
    assert result["triage_result"]["decision"] == "REQUEST_EVIDENCE"
    assert result["triage_result"]["category"] == "WRONG_ITEM"

    # Verify DynamoDB persistence, Decimal types, and TTL calculation
    assert len(fake_table.put_calls) == 1
    stored = fake_table.put_calls[0]
    assert stored["session_id"] == "sess-300"
    assert stored["run_id"] == "run-300"
    assert stored["status"] == "COMPLETED"
    assert isinstance(stored["order_amount"], Decimal)
    assert stored["order_amount"] == Decimal("299.99")
    assert isinstance(stored["triage_result"]["confidence"], Decimal)
    assert stored["expires_at"] == 1_800_000_000 + handler.TTL_SECONDS


def test_invalid_json_from_bedrock_raises_json_decode_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_table = FakeTable()
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = _make_bedrock_response(
        "Sorry, I cannot process this request right now."
    )

    monkeypatch.setattr(handler, "state_table", fake_table)
    monkeypatch.setattr(handler, "bedrock", fake_bedrock)

    with pytest.raises(json.JSONDecodeError):
        handler.lambda_handler(
            {
                "run_id": "run-bad-json",
                "session_id": "sess-bad-json",
                "order_id": "ORD-999",
                "order_amount": 25.0,
                "issue_summary": "Late delivery",
            },
            context=None,
        )

    assert len(fake_table.put_calls) == 0

@pytest.mark.parametrize(
    "bad_payload",
    [
        # Missing required 'next_action' and 'reason'
        {
            "decision": "AUTO_APPROVE_REFUND",
            "category": "DAMAGED_ITEM",
            "confidence": 0.9,
        },
        # Invalid decision literal
        {
            "decision": "FORCE_REFUND",
            "category": "DAMAGED_ITEM",
            "confidence": 0.9,
            "reason": "Damaged box",
            "next_action": "Refund",
        },
        # Confidence out of [0.0, 1.0] range
        {
            "decision": "ESCALATE_TO_HUMAN",
            "category": "MISSING_ITEM",
            "confidence": 1.45,
            "reason": "High-value claim",
            "next_action": "Review manually",
        },
    ],
)

def test_invalid_or_missing_triage_fields_fail_validation_without_persisting(
    agent_harness, bad_payload: dict
) -> None:
    agent_harness.set_reply_json(bad_payload)

    with pytest.raises(ValueError, match="Invalid Bedrock triage response schema"):
        handler.lambda_handler(
            {
                "run_id": "run-bad-schema",
                "session_id": "sess-bad-schema",
                "order_id": "ORD-777",
                "order_amount": 120.0,
                "issue_summary": "Reported issue",
            },
            context=None,
        )

    assert len(agent_harness.table.put_calls) == 0    