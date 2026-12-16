from __future__ import annotations

import copy
from decimal import Decimal
import importlib
import json
import sys
import threading
import time
from typing import Any
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
import pytest


def _ddb_error(code: str, message: str = "DynamoDB failure") -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": message}},
        "DynamoDB",
    )


class _FakeTable:
    """In-memory DynamoDB table supporting conditional writes, SET/REMOVE, and queries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_hook: Any = None
        self.update_hook: Any = None
        self.query_hook: Any = None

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
            return {"Item": copy.deepcopy(item)} if item is not None else {}

    def put_item(
        self,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> dict[str, Any]:
        if callable(self.put_hook):
            return self.put_hook(Item=Item, ConditionExpression=ConditionExpression)
        if isinstance(self.put_hook, Exception):
            raise self.put_hook

        key = self._key(Item["session_id"], Item["run_id"])
        with self._lock:
            if ConditionExpression and "attribute_not_exists" in ConditionExpression:
                if key in self.items:
                    raise _ddb_error("ConditionalCheckFailedException")
            self.items[key] = copy.deepcopy(Item)
        return {}

    def query(self, **kwargs: Any) -> dict[str, Any]:
        if callable(self.query_hook):
            return self.query_hook(**kwargs)
        with self._lock:
            rows = [copy.deepcopy(v) for v in self.items.values()]
        return {"Items": rows}

    def update_item(
        self,
        Key: dict[str, str],
        UpdateExpression: str,
        ConditionExpression: str | None = None,
        ExpressionAttributeNames: dict[str, str] | None = None,
        ExpressionAttributeValues: dict[str, Any] | None = None,
        ReturnValues: str | None = None,
    ) -> dict[str, Any]:
        if callable(self.update_hook):
            return self.update_hook(
                Key=Key,
                UpdateExpression=UpdateExpression,
                ConditionExpression=ConditionExpression,
                ExpressionAttributeNames=ExpressionAttributeNames,
                ExpressionAttributeValues=ExpressionAttributeValues,
                ReturnValues=ReturnValues,
            )
        if isinstance(self.update_hook, Exception):
            raise self.update_hook

        key = self._key(Key["session_id"], Key["run_id"])
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}

        with self._lock:
            current = self.items.get(key)
            if current is None:
                raise _ddb_error("ConditionalCheckFailedException")

            status_attr = names.get("#status", "status")
            if ConditionExpression:
                if "#status = :in_progress" in ConditionExpression and "owner_token = :owner" in ConditionExpression:
                    if (
                        current.get(status_attr) != values.get(":in_progress")
                        or current.get("owner_token") != values.get(":owner")
                    ):
                        raise _ddb_error("ConditionalCheckFailedException")
                elif "#status = :failed" in ConditionExpression:
                    if current.get(status_attr) != values.get(":failed"):
                        raise _ddb_error("ConditionalCheckFailedException")
                elif "#status = :in_progress" in ConditionExpression and "lease_until = :old_lease" in ConditionExpression:
                    if (
                        current.get(status_attr) != values.get(":in_progress")
                        or current.get("lease_until") != values.get(":old_lease")
                    ):
                        raise _ddb_error("ConditionalCheckFailedException")

            updated = copy.deepcopy(current)
            expr = UpdateExpression.strip()
            set_part = expr
            remove_part = ""
            if " REMOVE " in expr:
                set_part, remove_part = expr.split(" REMOVE ", 1)

            if set_part.startswith("SET "):
                for assignment in set_part.removeprefix("SET ").split(","):
                    if not assignment.strip():
                        continue
                    lhs, rhs = [side.strip() for side in assignment.strip().split(" = ", 1)]
                    attr_name = names.get(lhs, lhs)
                    value_key = rhs.split()[0]
                    updated[attr_name] = copy.deepcopy(values[value_key])

            if remove_part:
                for attr in remove_part.split(","):
                    attr_name = names.get(attr.strip(), attr.strip())
                    if attr_name:
                        updated.pop(attr_name, None)

            self.items[key] = updated
            return {"Attributes": copy.deepcopy(updated)} if ReturnValues == "ALL_NEW" else {}


def _valid_response() -> dict[str, Any]:
    body = json.dumps(
        {
            "decision": "AUTO_APPROVE_REFUND",
            "category": "DAMAGED_ITEM",
            "confidence": 0.94,
            "reason": "Damaged package verified.",
            "next_action": "Process full refund.",
        }
    )
    return {"output": {"message": {"content": [{"text": body}]}}}


@pytest.fixture
def handler_ctx(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("STATE_TABLE_NAME", "order-triage-agent-dev-state")
    monkeypatch.setenv("LAMBDA_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("BEDROCK_READ_TIMEOUT_SECONDS", "240")
    monkeypatch.setenv("LEASE_SECONDS", "360")

    table = _FakeTable()
    bedrock = MagicMock()
    bedrock.converse.return_value = _valid_response()

    ddb_resource = MagicMock()
    ddb_resource.Table.return_value = table

    import boto3

    monkeypatch.setattr(boto3, "resource", lambda *args, **kwargs: ddb_resource)
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: bedrock)

    mod_name = "src.agent.handler"
    if mod_name in sys.modules:
        del sys.modules[mod_name]

    mod = importlib.import_module(mod_name)
    mod.state_table = table
    mod.bedrock = bedrock
    return mod, table, bedrock


# ---------------------------------------------------------
# Nested structure conversions & session history
# ---------------------------------------------------------


def test_nested_list_and_dict_conversions(handler_ctx) -> None:
    mod, _, _ = handler_ctx

    nested = {
        "scores": [0.25, 0.75],
        "meta": [{"retries": 1, "weight": 2.5}, "plain"],
        "flag": False,
    }
    as_dynamo = mod._to_dynamo(nested)
    assert as_dynamo["scores"] == [Decimal("0.25"), Decimal("0.75")]
    assert as_dynamo["meta"][0]["weight"] == Decimal("2.5")

    back_from_dynamo = mod._from_dynamo(as_dynamo)
    assert back_from_dynamo["scores"] == [0.25, 0.75]
    assert back_from_dynamo["meta"][0]["weight"] == 2.5

    as_decimal = mod._to_decimal([1, 1.5, {"inner": 3.25}])
    assert as_decimal == [Decimal("1"), Decimal("1.5"), {"inner": Decimal("3.25")}]

    as_json = mod._to_json_safe([Decimal("1.5"), {"inner": Decimal("2")}])
    assert as_json == [1.5, {"inner": 2}]


def test_session_history_and_prior_runs_limit(handler_ctx) -> None:
    mod, table, _ = handler_ctx

    for idx in range(5):
        run_id = f"run-{idx:03d}"
        table.items[("sess-hist", run_id)] = {
            "session_id": "sess-hist",
            "run_id": run_id,
            "order_id": f"ord-{idx}",
            "status": "COMPLETED",
            "created_at": 100 + idx,
            "triage_result": {
                "decision": "AUTO_APPROVE_REFUND",
                "category": "DAMAGED_ITEM",
            },
        }

    if hasattr(mod, "_get_session_history"):
        history = mod._get_session_history("sess-hist")
        assert len(history) >= 1

    prior = mod._load_prior_session_runs("sess-hist", current_run_id="run-999", limit=2)
    assert len(prior) <= 2


# ---------------------------------------------------------
# Lease calculation, extension, and contention errors
# ---------------------------------------------------------


def test_compute_lease_seconds_with_context_and_fallback(handler_ctx) -> None:
    mod, _, _ = handler_ctx

    class ActiveContext:
        def get_remaining_time_in_millis(self) -> int:
            return 420_000  # 420s remaining

    class FailingContext:
        def get_remaining_time_in_millis(self) -> int:
            raise TimeoutError("no remaining time")

    assert mod._compute_lease_seconds(ActiveContext()) >= 420
    assert mod._compute_lease_seconds(FailingContext()) == mod.LEASE_SECONDS
    assert mod._compute_lease_seconds(None) == mod.LEASE_SECONDS


def test_extend_run_lease_success_conflict_and_service_error(
    monkeypatch: pytest.MonkeyPatch,
    handler_ctx,
) -> None:
    mod, table, _ = handler_ctx
    monkeypatch.setattr(time, "time", lambda: 5_000)

    table.items[("s-lease", "r-lease")] = {
        "session_id": "s-lease",
        "run_id": "r-lease",
        "status": "IN_PROGRESS",
        "owner_token": "tok-1",
        "lease_until": 5_050,
    }

    assert mod._extend_run_lease("s-lease", "r-lease", "tok-1", 300) is True
    assert table.items[("s-lease", "r-lease")]["lease_until"] >= 5_300

    # Wrong owner triggers ConditionalCheckFailedException -> returns False
    assert mod._extend_run_lease("s-lease", "r-lease", "wrong-tok", 300) is False

    # Non-conditional ClientError propagates
    table.update_hook = _ddb_error("InternalServerError")
    with pytest.raises(ClientError) as exc_info:
        mod._extend_run_lease("s-lease", "r-lease", "tok-1", 300)
    assert exc_info.value.response["Error"]["Code"] == "InternalServerError"


def test_claim_run_propagates_non_conditional_client_error(handler_ctx) -> None:
    mod, table, _ = handler_ctx
    table.put_hook = _ddb_error("ProvisionedThroughputExceededException")

    with pytest.raises(ClientError) as exc_info:
        mod._claim_run("s-err", "r-err", "ord-err")
    assert exc_info.value.response["Error"]["Code"] == "ProvisionedThroughputExceededException"


def test_lambda_handler_handles_lease_extension_loss_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    handler_ctx,
) -> None:
    mod, table, bedrock = handler_ctx
    monkeypatch.setattr(mod, "_emit_progress", lambda **kwargs: None)

    def fail_extend_only(**kwargs: Any) -> dict[str, Any]:
        if "lease_until" in kwargs.get("UpdateExpression", ""):
            table.items[("s-lost", "r-lost")]["owner_token"] = "other-owner"
            raise _ddb_error("ConditionalCheckFailedException")
        return _FakeTable.update_item(table, **kwargs)

    table.update_hook = fail_extend_only

    resp = mod.lambda_handler(
        {
            "session_id": "s-lost",
            "run_id": "r-lost",
            "order_id": "ord-lost",
            "issue_summary": "Item missing",
            "order_amount": 20.0,
        },
        None,
    )
    assert resp["statusCode"] == 202
    assert bedrock.converse.call_count == 0


# ---------------------------------------------------------
# Batch worker_count & validation guards
# ---------------------------------------------------------


def test_lambda_handler_batch_worker_pool_and_missing_fields(
    monkeypatch: pytest.MonkeyPatch,
    handler_ctx,
) -> None:
    mod, _, bedrock = handler_ctx
    monkeypatch.setattr(mod, "_emit_progress", lambda **kwargs: None)

    items = [
        {
            "session_id": f"sess-w-{i}",
            "run_id": f"run-w-{i}",
            "order_id": f"ord-w-{i}",
            "issue_summary": "Damaged seal",
            "order_amount": 19.99,
        }
        for i in range(5)
    ]

    result = mod.lambda_handler({"items": items, "worker_count": 3}, None)
    assert result["statusCode"] == 200
    assert result["worker_count"] == 3
    assert len(result["results"]) == 5
    assert bedrock.converse.call_count == 5

    with pytest.raises(ValueError, match="session_id, run_id, and order_id"):
        mod.lambda_handler({"session_id": "s-1", "run_id": "r-1", "order_id": ""}, None)