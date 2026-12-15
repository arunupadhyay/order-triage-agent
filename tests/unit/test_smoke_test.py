import json
from typing import Any
from unittest.mock import MagicMock

from botocore.exceptions import ClientError

from src.agent import handler


class _FakeTable:
    """In-memory DynamoDB table fake used by the smoke test."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.query_calls: list[dict[str, Any]] = []

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        item = self.items.get((Key["session_id"], Key["run_id"]))
        return {"Item": item} if item is not None else {}

    def query(
            self,
            KeyConditionExpression=None,
            Limit=None,
            ScanIndexForward=True,
        ):
        self.query_calls.append({
            "Limit": Limit,
            "ScanIndexForward": ScanIndexForward,
        })

        # All records in these unit tests can be filtered by a test helper
        # or by adding an explicit session_id argument to the fake.
        matching = list(self.items.values())

        matching.sort(
            key=lambda x: x["run_id"],
            reverse=not ScanIndexForward,
        )

        if Limit is not None:
            matching = matching[:Limit]

        return {"Items": copy.deepcopy(matching)}


    def put_item(
        self,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        key = (Item["session_id"], Item["run_id"])
        if (
            ConditionExpression
            and "attribute_not_exists" in ConditionExpression
            and key in self.items
        ):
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


def test_lambda_handler_emits_progress(
    monkeypatch, capsys
) -> None:
    fake_table = _FakeTable()
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = {
        "output": {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "text": json.dumps(
                            {
                                "decision": "AUTO_APPROVE_REFUND",
                                "category": "DAMAGED_ITEM",
                                "confidence": 0.92,
                                "reason": "Low-value damaged item.",
                                "next_action": "Process refund.",
                            }
                        )
                    }
                ],
            }
        }
    }

    monkeypatch.setattr(handler, "state_table", fake_table)
    monkeypatch.setattr(handler, "bedrock", fake_bedrock)

    response = handler.lambda_handler(
        {
            "run_id": "run-smoke-1",
            "session_id": "sess-smoke-1",
            "order_id": "ORD-1001",
        },
        None,
    )

    assert response["statusCode"] == 200
    assert response["run_id"] == "run-smoke-1"
    assert response["session_id"] == "sess-smoke-1"
    assert response["order_id"] == "ORD-1001"
    assert response["status"] == "completed"
    assert len(fake_table.put_calls) == 1

    captured = capsys.readouterr()
    progress_events = [
        json.loads(line)
        for line in captured.out.strip().splitlines()
        if line.strip().startswith("{") and '"type": "progress"' in line
    ]
    assert len(progress_events) >= 1
    assert progress_events[0]["type"] == "progress"
    assert progress_events[0]["step"] == "init_triage"
