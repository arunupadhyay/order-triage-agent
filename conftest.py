import json
import os
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("STATE_TABLE_NAME", "order-triage-agent-dev-state")

from src.agent import handler


class FakeDynamoTable:
    """In-memory fake for boto3 DynamoDB Table supporting get_item, query, and put_item."""

    def __init__(self, initial_items: list[dict[str, Any]] | None = None) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.query_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

        for item in initial_items or []:
            self.items[(item["session_id"], item["run_id"])] = item

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        self.get_calls.append(Key)
        item = self.items.get((Key["session_id"], Key["run_id"]))
        return {"Item": item} if item is not None else {}

    def put_item(
            self,
            Item: dict[str, Any],
            ConditionExpression: Any = None,
        ) -> dict[str, Any]:
        key = (Item["session_id"], Item["run_id"])
        if ConditionExpression and "attribute_not_exists" in ConditionExpression and key in self.items:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "The conditional request failed",
                    }
                },
                "PutItem",
            )
        self.items[key] = Item
        self.put_calls.append(Item)
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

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

    def _conditional_put_item(
        items: dict[tuple[str, str], dict[str, Any]],
        put_calls: list[Any],
        item: dict[str, Any],
        condition_expression: Any = None,
        record_condition: bool = False,
    ) -> dict[str, Any]:
        key = (item["session_id"], item["run_id"])
        if record_condition:
            put_calls.append({"Item": item, "ConditionExpression": condition_expression})
        else:
            put_calls.append(item)

        if condition_expression is not None and key in items:
            raise ClientError(
                error_response={
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "Conditional check failed",
                    }
                },
                operation_name="PutItem",
            )

        items[key] = item
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}


@dataclass
class AgentTestHarness:
    table: FakeDynamoTable
    bedrock: MagicMock
    set_reply_text: Any = field(init=False)
    set_reply_json: Any = field(init=False)

    def __post_init__(self) -> None:
        self.set_reply_text = self._set_reply_text
        self.set_reply_json = self._set_reply_json
        self._set_reply_json(
            {
                "decision": "AUTO_APPROVE_REFUND",
                "category": "DAMAGED_ITEM",
                "confidence": 0.92,
                "reason": "Low-value damaged item.",
                "next_action": "Process refund.",
            }
        )

    def _set_reply_text(self, text: str) -> None:
        self.bedrock.converse.return_value = {
            "output": {
                "message": {
                    "role": "assistant",
                    "content": [{"text": text}],
                }
            }
        }

    def _set_reply_json(self, payload: dict[str, Any], fenced: bool = False) -> None:
        raw = json.dumps(payload)
        if fenced:
            raw = f"```json\n{raw}\n```"
        self._set_reply_text(raw)


@pytest.fixture
def agent_harness(monkeypatch: pytest.MonkeyPatch) -> AgentTestHarness:
    """Patch handler.state_table and handler.bedrock with isolated fakes per test."""
    table = FakeDynamoTable()
    bedrock = MagicMock()
    harness = AgentTestHarness(table=table, bedrock=bedrock)

    monkeypatch.setattr(handler, "state_table", table)
    monkeypatch.setattr(handler, "bedrock", bedrock)
    return harness