import json
import os
from typing import Any
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("STATE_TABLE_NAME", "order-triage-agent-dev-state")

from src.agent import handler


class _FakeTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        item = self.items.get((Key["session_id"], Key["run_id"]))
        return {"Item": item} if item else {}

    def query(self, **kwargs: Any) -> dict[str, Any]:
        return {"Items": []}

    def put_item(self, Item: dict[str, Any]) -> dict[str, Any]:
        self.items[(Item["session_id"], Item["run_id"])] = Item
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}


def test_lambda_handler_emits_progress(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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

    captured = capsys.readouterr()
    progress_events = [
        json.loads(line)
        for line in captured.out.strip().splitlines()
        if line.strip().startswith("{") and '"type": "progress"' in line
    ]
    assert len(progress_events) >= 1
    assert progress_events[0]["type"] == "progress"
    assert progress_events[0]["step"] == "init_triage"