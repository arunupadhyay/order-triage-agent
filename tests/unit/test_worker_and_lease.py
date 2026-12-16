from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from typing import Any
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
import pytest


class FakeStateTable:
    """In-memory DynamoDB table fake supporting conditional put_item and update_item."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _key(session_id: str, run_id: str) -> tuple[str, str]:
        return (str(session_id), str(run_id))

    def get_item(
        self,
        Key: dict[str, str],
        ConsistentRead: bool = False,
    ) -> dict[str, Any]:
        del ConsistentRead
        with self._lock:
            item = self.items.get(self._key(Key["session_id"], Key["run_id"]))
            return {"Item": dict(item)} if item is not None else {}

    def put_item(
        self,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> dict[str, Any]:
        key = self._key(Item["session_id"], Item["run_id"])
        with self._lock:
            if ConditionExpression and "attribute_not_exists" in ConditionExpression:
                if key in self.items:
                    raise ClientError(
                        {
                            "Error": {
                                "Code": "ConditionalCheckFailedException",
                                "Message": "Item already exists",
                            }
                        },
                        "PutItem",
                    )
            self.items[key] = dict(Item)
        return {}

    def update_item(
        self,
        Key: dict[str, str],
        UpdateExpression: str,
        ConditionExpression: str | None = None,
        ExpressionAttributeNames: dict[str, str] | None = None,
        ExpressionAttributeValues: dict[str, Any] | None = None,
        ReturnValues: str | None = None,
    ) -> dict[str, Any]:
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        key = self._key(Key["session_id"], Key["run_id"])

        with self._lock:
            current = self.items.get(key)
            if current is None:
                raise ClientError(
                    {
                        "Error": {
                            "Code": "ConditionalCheckFailedException",
                            "Message": "Item not found",
                        }
                    },
                    "UpdateItem",
                )

            if ConditionExpression:
                status_attr = names.get("#status", "status")
                if "#status = :in_progress" in ConditionExpression and "owner_token = :owner" in ConditionExpression:
                    if not (
                        current.get(status_attr) == values.get(":in_progress")
                        and current.get("owner_token") == values.get(":owner")
                    ):
                        raise ClientError(
                            {
                                "Error": {
                                    "Code": "ConditionalCheckFailedException",
                                    "Message": "Owner or status mismatch",
                                }
                            },
                            "UpdateItem",
                        )
                elif "#status = :in_progress" in ConditionExpression and "lease_until = :old_lease" in ConditionExpression:
                    if not (
                        current.get(status_attr) == values.get(":in_progress")
                        and current.get("lease_until") == values.get(":old_lease")
                    ):
                        raise ClientError(
                            {
                                "Error": {
                                    "Code": "ConditionalCheckFailedException",
                                    "Message": "Lease changed",
                                }
                            },
                            "UpdateItem",
                        )
                elif "#status = :failed" in ConditionExpression:
                    if current.get(status_attr) != values.get(":failed"):
                        raise ClientError(
                            {
                                "Error": {
                                    "Code": "ConditionalCheckFailedException",
                                    "Message": "Status not FAILED",
                                }
                            },
                            "UpdateItem",
                        )

            updated = dict(current)
            if "SET " in UpdateExpression:
                set_part = UpdateExpression.split("SET ", 1)[1].split(" REMOVE ", 1)[0]
                for assignment in [part.strip() for part in set_part.split(",") if part.strip()]:
                    lhs, rhs = [side.strip() for side in assignment.split("=", 1)]
                    attr_name = names.get(lhs, lhs)
                    updated[attr_name] = values[rhs]

            if "REMOVE " in UpdateExpression:
                remove_part = UpdateExpression.split(" REMOVE ", 1)[1].strip()
                for attr in [a.strip() for a in remove_part.split(",") if a.strip()]:
                    resolved_attr = names.get(attr, attr)
                    updated.pop(resolved_attr, None)

            self.items[key] = updated
            return {"Attributes": dict(updated)} if ReturnValues == "ALL_NEW" else {}

    def query(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"Items": []}


def _make_bedrock_response(decision: str = "AUTO_APPROVE_REFUND") -> dict[str, Any]:
    payload = {
        "decision": decision,
        "category": "DAMAGED_ITEM",
        "confidence": 0.95,
        "reason": "Damaged item under $100 with clear description.",
        "next_action": "Issue refund automatically.",
    }
    return {
        "output": {
            "message": {
                "content": [{"text": json.dumps(payload)}],
            }
        }
    }


@pytest.fixture
def handler_module(monkeypatch: pytest.MonkeyPatch):
    """Load src.agent.handler cleanly with fake DynamoDB table and mocked Bedrock client."""
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("STATE_TABLE_NAME", "order-triage-agent-dev-state")
    monkeypatch.setenv("LAMBDA_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("BEDROCK_READ_TIMEOUT_SECONDS", "240")
    monkeypatch.setenv("LEASE_SECONDS", "360")

    fake_table = FakeStateTable()
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = _make_bedrock_response()

    fake_dynamodb_resource = MagicMock()
    fake_dynamodb_resource.Table.return_value = fake_table

    import boto3

    monkeypatch.setattr(boto3, "resource", lambda *args, **kwargs: fake_dynamodb_resource)
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: fake_bedrock)

    module_name = "src.agent.handler"
    if module_name in sys.modules:
        del sys.modules[module_name]

    mod = importlib.import_module(module_name)
    mod.state_table = fake_table
    mod.bedrock = fake_bedrock
    return mod, fake_table, fake_bedrock


def test_configurable_worker_count_parallel_execution(
    monkeypatch: pytest.MonkeyPatch,
    handler_module,
) -> None:
    mod, _, fake_bedrock = handler_module
    monkeypatch.setenv("WORKER_COUNT", "3")

    active_workers = 0
    peak_workers = 0
    lock = threading.Lock()

    def slow_converse(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        nonlocal active_workers, peak_workers
        with lock:
            active_workers += 1
            peak_workers = max(peak_workers, active_workers)
        time.sleep(0.05)
        with lock:
            active_workers -= 1
        return _make_bedrock_response()

    fake_bedrock.converse.side_effect = slow_converse

    items = [
        {
            "session_id": f"sess-{i}",
            "run_id": f"run-{i}",
            "order_id": f"ord-{i}",
            "issue_summary": "Item arrived damaged",
            "order_amount": 45.0,
        }
        for i in range(6)
    ]

    response = mod.lambda_handler({"items": items, "worker_count": 3}, context=None)

    assert response["statusCode"] == 200
    assert response["worker_count"] == 3
    assert len(response["results"]) == 6
    assert all(res["status"] == "completed" for res in response["results"])
    assert fake_bedrock.converse.call_count == 6
    assert peak_workers <= 3


def test_over_120s_bedrock_call_prevents_duplicate_inference(
    monkeypatch: pytest.MonkeyPatch,
    handler_module,
) -> None:
    mod, fake_table, fake_bedrock = handler_module

    base_time = 1_700_000_000
    current_time = base_time
    monkeypatch.setattr(time, "time", lambda: current_time)

    first_started = threading.Event()
    allow_first_finish = threading.Event()
    duplicate_result: dict[str, Any] = {}

    def converse_taking_150s(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        nonlocal current_time
        first_started.set()
        # Advance clock past 120 seconds (150s total) while first invocation is active
        current_time = base_time + 150
        assert allow_first_finish.wait(timeout=2.0)
        return _make_bedrock_response()

    fake_bedrock.converse.side_effect = converse_taking_150s

    event = {
        "session_id": "sess-long-1",
        "run_id": "run-long-1",
        "order_id": "ord-long-1",
        "issue_summary": "Late delivery and damaged box",
        "order_amount": 75.0,
    }

    first_thread = threading.Thread(
        target=lambda: duplicate_result.update({"first": mod.lambda_handler(event, None)})
    )
    first_thread.start()

    assert first_started.wait(timeout=2.0)

    # Duplicate/retry invocation arrives at t = base_time + 150 (>120s elapsed)
    dup_resp = mod.lambda_handler(event, None)
    assert dup_resp["statusCode"] == 202
    assert dup_resp["status"] == "IN_PROGRESS"
    assert dup_resp["lease_until"] > current_time

    # Release the original invocation to finish and persist completion
    allow_first_finish.set()
    first_thread.join(timeout=2.0)

    first_resp = duplicate_result["first"]
    assert first_resp["statusCode"] == 200
    assert first_resp["status"] == "completed"
    assert fake_bedrock.converse.call_count == 1

    persisted = fake_table.items[("sess-long-1", "run-long-1")]
    assert persisted["status"] == "COMPLETED"
    assert "lease_until" not in persisted


def test_reclaim_allowed_only_after_lease_expires(
    monkeypatch: pytest.MonkeyPatch,
    handler_module,
) -> None:
    mod, fake_table, fake_bedrock = handler_module

    t0 = 1_700_000_500
    monkeypatch.setattr(time, "time", lambda: t0)

    fake_table.items[("sess-stale", "run-stale")] = {
        "session_id": "sess-stale",
        "run_id": "run-stale",
        "order_id": "ord-stale",
        "status": "IN_PROGRESS",
        "owner_token": "stale-owner",
        "lease_until": t0 + 100,
        "created_at": t0 - 260,
        "expires_at": t0 + 86400,
    }

    # Before lease expires: duplicate gets 202 and Bedrock is not called
    resp_before = mod.lambda_handler(
        {
            "session_id": "sess-stale",
            "run_id": "run-stale",
            "order_id": "ord-stale",
            "issue_summary": "Damaged item",
            "order_amount": 50.0,
        },
        None,
    )
    assert resp_before["statusCode"] == 202
    assert fake_bedrock.converse.call_count == 0

    # After lease expires: a new worker reclaims ownership and completes
    monkeypatch.setattr(time, "time", lambda: t0 + 101)
    resp_after = mod.lambda_handler(
        {
            "session_id": "sess-stale",
            "run_id": "run-stale",
            "order_id": "ord-stale",
            "issue_summary": "Damaged item",
            "order_amount": 50.0,
        },
        None,
    )
    assert resp_after["statusCode"] == 200
    assert resp_after["status"] == "completed"
    assert fake_bedrock.converse.call_count == 1