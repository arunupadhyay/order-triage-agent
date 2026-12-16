
import copy
import json
import os
import time
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

# Set this before importing handler because STATE_TABLE_NAME is read at import.
os.environ.setdefault("STATE_TABLE_NAME", "test-order-triage-table")

from src.agent import handler


class FakeTable:
    """In-memory DynamoDB table supporting the operations used by handler.py."""

    def __init__(self):
        self.items = {}
        self.put_calls = []
        self.get_calls = []
        self.query_calls = []
        self.update_calls = []
        self.delete_calls = []

    @staticmethod
    def _key(item):
        return (item["session_id"], item["run_id"])

    @staticmethod
    def _conditional_error():
        return ClientError(
            {
                "Error": {
                    "Code": "ConditionalCheckFailedException",
                    "Message": "Conditional request failed",
                }
            },
            "FakeDynamoDB",
        )

    def put_item(self, Item, ConditionExpression=None):
        self.put_calls.append(copy.deepcopy(Item))
        key = self._key(Item)

        if ConditionExpression and key in self.items:
            raise self._conditional_error()

        self.items[key] = copy.deepcopy(Item)
        return {}

    def get_item(self, Key, ConsistentRead=False):
        self.get_calls.append({
            "Key": copy.deepcopy(Key),
            "ConsistentRead": ConsistentRead,
        })

        item = self.items.get((Key["session_id"], Key["run_id"]))
        return {"Item": copy.deepcopy(item)} if item else {}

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

        session_id = None

        # The production query uses Key("session_id").eq(session_id).
        # The fake stores the session ID from the expression's string form
        # only indirectly, so tests can use the single-session helper below.
        matching = list(self.items.values())

        if session_id is not None:
            matching = [
                item for item in matching
                if item["session_id"] == session_id
            ]

        matching.sort(key=lambda x: x["run_id"], reverse=not ScanIndexForward)

        if Limit is not None:
            matching = matching[:Limit]

        return {"Items": copy.deepcopy(matching)}

    def update_item(
        self,
        Key,
        UpdateExpression,
        ConditionExpression=None,
        ExpressionAttributeNames=None,
        ExpressionAttributeValues=None,
        ReturnValues=None,
    ):
        self.update_calls.append({
            "Key": copy.deepcopy(Key),
            "UpdateExpression": UpdateExpression,
            "ConditionExpression": ConditionExpression,
        })

        key = (Key["session_id"], Key["run_id"])
        item = self.items.get(key)

        values = ExpressionAttributeValues or {}
        names = ExpressionAttributeNames or {}

        if item is None:
            raise self._conditional_error()

        status_field = names.get("#status", "status")
        current_status = item.get(status_field)

        # Completion and failure ownership conditions.
        if ConditionExpression and "owner_token = :owner" in ConditionExpression:
            if (
                current_status != values.get(":in_progress")
                or item.get("owner_token") != values.get(":owner")
            ):
                raise self._conditional_error()

        # Reclaim a failed run.
        elif ConditionExpression and "#status = :failed" in ConditionExpression:
            if current_status != values.get(":failed"):
                raise self._conditional_error()

        # Reclaim an expired IN_PROGRESS run.
        elif ConditionExpression and "lease_until = :old_lease" in ConditionExpression:
            if (
                current_status != values.get(":in_progress")
                or item.get("lease_until") != values.get(":old_lease")
            ):
                raise self._conditional_error()

        # Apply SET and REMOVE assignments cleanly.
        update_expr = UpdateExpression.strip()
        set_section = update_expr
        remove_section = ""

        if " REMOVE " in update_expr:
            set_section, remove_section = update_expr.split(" REMOVE ", 1)

        if set_section.startswith("SET "):
            assignments = set_section.removeprefix("SET ").split(",")
            for assignment in assignments:
                if not assignment.strip():
                    continue
                field, placeholder = assignment.strip().split(" = ", 1)
                attr_name = names.get(field.strip(), field.strip())
                value_key = placeholder.strip().split()[0]
                item[attr_name] = copy.deepcopy(values[value_key])

        if remove_section:
            for attr in remove_section.split(","):
                attr_name = names.get(attr.strip(), attr.strip())
                if attr_name:
                    item.pop(attr_name, None)

        self.items[key] = item

        if ReturnValues == "ALL_NEW":
            return {"Attributes": copy.deepcopy(item)}

        return {}

    def delete_item(
        self,
        Key,
        ConditionExpression=None,
        ReturnValues=None,
    ):
        self.delete_calls.append(copy.deepcopy(Key))
        key = (Key["session_id"], Key["run_id"])
        item = self.items.get(key)

        if ConditionExpression and item is None:
            raise self._conditional_error()

        if item is not None:
            del self.items[key]
            return {"Attributes": item} if ReturnValues == "ALL_OLD" else {}

        return {}


@pytest.fixture
def fake_table(monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(handler, "state_table", table)
    return table


@pytest.fixture
def mock_bedrock(monkeypatch):
    class FakeBedrock:
        def __init__(self):
            self.calls = []

        def converse(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "output": {
                    "message": {
                        "content": [
                            {
                                "text": json.dumps({
                                    "decision": "AUTO_APPROVE_REFUND",
                                    "category": "DAMAGED_ITEM",
                                    "confidence": 0.95,
                                    "reason": "The item arrived damaged.",
                                    "next_action": "Issue a refund.",
                                })
                            }
                        ]
                    }
                }
            }

    client = FakeBedrock()
    monkeypatch.setattr(handler, "bedrock", client)
    return client


def make_item(
    session_id="session-1",
    run_id="run-1",
    status="COMPLETED",
    created_at=100,
    **kwargs,
):
    return {
        "session_id": session_id,
        "run_id": run_id,
        "order_id": "order-1",
        "status": status,
        "created_at": created_at,
        "expires_at": 9999999999,
        **kwargs,
    }


# ---------------------------------------------------------
# 1. DynamoDB conversion tests
# ---------------------------------------------------------

def test_to_dynamo_converts_float_to_decimal():
    result = handler._to_dynamo({
        "confidence": 0.95,
        "nested": {"amount": 12.50},
    })

    assert result["confidence"] == Decimal("0.95")
    assert result["nested"]["amount"] == Decimal("12.5")


def test_from_dynamo_converts_decimal_to_python_number():
    result = handler._from_dynamo({
        "confidence": Decimal("0.95"),
        "count": Decimal("2"),
    })

    assert result == {
        "confidence": 0.95,
        "count": 2,
    }


def test_to_decimal_converts_nested_numbers():
    result = handler._to_decimal({
        "confidence": 0.95,
        "count": 2,
        "enabled": True,
    })

    assert result["confidence"] == Decimal("0.95")
    assert result["count"] == Decimal("2")
    assert result["enabled"] is True


def test_to_json_safe_converts_decimal():
    result = handler._to_json_safe({
        "confidence": Decimal("0.95"),
        "count": Decimal("2"),
    })

    assert result == {
        "confidence": 0.95,
        "count": 2,
    }


# ---------------------------------------------------------
# 2. Existing run and session history tests
# ---------------------------------------------------------

def test_get_existing_run_uses_consistent_read(fake_table):
    fake_table.items[("session-1", "run-1")] = make_item()

    result = handler._get_existing_run("session-1", "run-1")

    assert result["run_id"] == "run-1"
    assert fake_table.get_calls[0]["ConsistentRead"] is True


def test_get_existing_run_returns_none_for_missing_record(fake_table):
    result = handler._get_existing_run("session-1", "missing")

    assert result is None


def test_load_prior_session_runs_excludes_current_and_incomplete(fake_table):
    fake_table.items[("session-1", "run-001")] = make_item(
        run_id="run-001",
        triage_result={
            "decision": "AUTO_APPROVE_REFUND",
            "category": "DAMAGED_ITEM",
        },
    )

    fake_table.items[("session-1", "run-002")] = make_item(
        run_id="run-002",
        status="IN_PROGRESS",
    )

    fake_table.items[("session-1", "run-003")] = make_item(
        run_id="run-003",
        triage_result={
            "decision": "ESCALATE_TO_HUMAN",
            "category": "OTHER",
        },
    )

    result = handler._load_prior_session_runs(
        session_id="session-1",
        current_run_id="run-003",
    )

    assert len(result) == 1
    assert result[0]["run_id"] == "run-001"
    assert result[0]["decision"] == "AUTO_APPROVE_REFUND"


# ---------------------------------------------------------
# 3. Run claim tests
# ---------------------------------------------------------

def test_claim_run_creates_new_in_progress_record(
    fake_table,
    monkeypatch,
):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    result = handler._claim_run(
        session_id="session-1",
        run_id="run-1",
        order_id="order-1",
    )

    assert result["claimed"] is True
    assert result["owner_token"]

    record = fake_table.items[("session-1", "run-1")]

    assert record["status"] == "IN_PROGRESS"
    assert record["owner_token"] == result["owner_token"]
    assert record["lease_until"] == 1000 + handler.LEASE_SECONDS


def test_claim_run_returns_completed_record_for_duplicate(
    fake_table,
    monkeypatch,
):
    fake_table.items[("session-1", "run-1")] = make_item(
        status="COMPLETED",
        triage_result={"decision": "AUTO_APPROVE_REFUND"},
    )

    result = handler._claim_run(
        "session-1",
        "run-1",
        "order-1",
    )

    assert result["claimed"] is False
    assert result["status"] == "COMPLETED"
    assert result["record"]["triage_result"]["decision"] == "AUTO_APPROVE_REFUND"


def test_claim_run_does_not_claim_active_run(fake_table, monkeypatch):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        lease_until=1100,
        owner_token="existing-owner",
    )

    result = handler._claim_run(
        "session-1",
        "run-1",
        "order-1",
    )

    assert result["claimed"] is False
    assert result["status"] == "IN_PROGRESS"
    assert result["lease_until"] == 1100


def test_claim_run_reclaims_failed_run(fake_table, monkeypatch):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="FAILED",
        owner_token="old-owner",
    )

    result = handler._claim_run(
        "session-1",
        "run-1",
        "order-1",
    )

    assert result["claimed"] is True

    record = fake_table.items[("session-1", "run-1")]
    assert record["status"] == "IN_PROGRESS"
    assert record["owner_token"] == result["owner_token"]
    assert record["owner_token"] != "old-owner"


def test_claim_run_reclaims_expired_lease(fake_table, monkeypatch):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        lease_until=900,
        owner_token="old-owner",
    )

    result = handler._claim_run(
        "session-1",
        "run-1",
        "order-1",
    )

    assert result["claimed"] is True

    record = fake_table.items[("session-1", "run-1")]
    assert record["owner_token"] == result["owner_token"]
    assert record["owner_token"] != "old-owner"
    assert record["lease_until"] == 1000 + handler.LEASE_SECONDS


def test_claim_run_does_not_reclaim_unexpired_lease(fake_table, monkeypatch):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        lease_until=1001,
        owner_token="old-owner",
    )

    result = handler._claim_run(
        "session-1",
        "run-1",
        "order-1",
    )

    assert result["claimed"] is False
    assert result["status"] == "IN_PROGRESS"


# ---------------------------------------------------------
# 4. Ownership and persistence tests
# ---------------------------------------------------------

def test_persist_completed_run_updates_record_for_current_owner(fake_table):
    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="owner-1",
    )

    record = make_item(
        status="COMPLETED",
        created_at=200,
        triage_result={
            "decision": "AUTO_APPROVE_REFUND",
            "confidence": Decimal("0.95"),
        },
        order_amount=Decimal("50"),
    )

    result = handler._persist_completed_run(record, "owner-1")

    assert result["status"] == "COMPLETED"
    assert result["triage_result"]["decision"] == "AUTO_APPROVE_REFUND"


def test_persist_completed_run_rejects_stale_owner(fake_table):
    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="new-owner",
    )

    record = make_item(
        status="COMPLETED",
        triage_result={"decision": "AUTO_APPROVE_REFUND"},
        order_amount=Decimal("50"),
    )

    with pytest.raises(ClientError):
        handler._persist_completed_run(record, "old-owner")


def test_persist_completed_run_sets_actual_completion_time(
    fake_table,
    monkeypatch,
):
    """This test exposes the created_at/completed_at bug in the current handler."""
    monkeypatch.setattr(handler.time, "time", lambda: 500)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="owner-1",
    )

    record = make_item(
        status="COMPLETED",
        created_at=100,
        triage_result={"decision": "AUTO_APPROVE_REFUND"},
        order_amount=Decimal("50"),
    )

    result = handler._persist_completed_run(record, "owner-1")

    assert result["completed_at"] == 500


def test_mark_run_failed_for_current_owner(fake_table, monkeypatch):
    monkeypatch.setattr(handler.time, "time", lambda: 500)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="owner-1",
    )

    handler._mark_run_failed(
        "session-1",
        "run-1",
        "owner-1",
        "Bedrock error",
    )

    record = fake_table.items[("session-1", "run-1")]

    assert record["status"] == "FAILED"
    assert record["error_message"] == "Bedrock error"
    assert record["updated_at"] == 500


def test_mark_run_failed_does_not_overwrite_new_owner(fake_table):
    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="new-owner",
    )

    # A stale owner must not be allowed to mark the new owner's run FAILED.
    handler._mark_run_failed(
        "session-1",
        "run-1",
        "old-owner",
        "Old invocation failed",
    )

    record = fake_table.items[("session-1", "run-1")]

    assert record["status"] == "IN_PROGRESS"
    assert record["owner_token"] == "new-owner"


# ---------------------------------------------------------
# 5. Delete tests
# ---------------------------------------------------------

def test_delete_run_record_deletes_existing_record(fake_table):
    fake_table.items[("session-1", "run-1")] = make_item()

    result = handler._delete_run_record("session-1", "run-1")

    assert result is True
    assert ("session-1", "run-1") not in fake_table.items


def test_delete_run_record_returns_false_when_missing(fake_table):
    result = handler._delete_run_record("session-1", "missing")

    assert result is False


def test_delete_run_record_rejects_empty_identifiers():
    with pytest.raises(ValueError):
        handler._delete_run_record("", "run-1")


# ---------------------------------------------------------
# 6. Bedrock parsing and validation tests
# ---------------------------------------------------------

def test_bedrock_converse_parses_markdown_fenced_json(monkeypatch):
    class FakeBedrock:
        def converse(self, **kwargs):
            return {
                "output": {
                    "message": {
                        "content": [{
                            "text": """```json
{
  "decision": "AUTO_APPROVE_REFUND",
  "category": "DAMAGED_ITEM",
  "confidence": 0.95,
  "reason": "The item arrived damaged.",
  "next_action": "Issue a refund."
}
```"""
                        }]
                    }
                }
            }

    monkeypatch.setattr(handler, "bedrock", FakeBedrock())

    result = handler._invoke_bedrock_triage(
        order_id="order-1",
        issue_summary="Item arrived damaged",
        order_amount=50,
        prior_runs=[],
    )

    assert result["decision"] == "AUTO_APPROVE_REFUND"
    assert result["category"] == "DAMAGED_ITEM"
    assert result["confidence"] == 0.95


def test_bedrock_converse_rejects_invalid_json(monkeypatch):
    class FakeBedrock:
        def converse(self, **kwargs):
            return {
                "output": {
                    "message": {
                        "content": [{"text": "This is not JSON"}]
                    }
                }
            }

    monkeypatch.setattr(handler, "bedrock", FakeBedrock())

    with pytest.raises(json.JSONDecodeError):
        handler._invoke_bedrock_triage(
            "order-1",
            "Damaged item",
            50,
            [],
        )


def test_bedrock_converse_rejects_invalid_schema(monkeypatch):
    class FakeBedrock:
        def converse(self, **kwargs):
            return {
                "output": {
                    "message": {
                        "content": [{
                            "text": json.dumps({
                                "decision": "INVALID_DECISION",
                                "category": "DAMAGED_ITEM",
                                "confidence": 0.95,
                                "reason": "Damaged item",
                                "next_action": "Refund",
                            })
                        }]
                    }
                }
            }

    monkeypatch.setattr(handler, "bedrock", FakeBedrock())

    with pytest.raises(ValueError, match="Invalid Bedrock triage response schema"):
        handler._invoke_bedrock_triage(
            "order-1",
            "Damaged item",
            50,
            [],
        )


# ---------------------------------------------------------
# 7. Lambda handler integration tests
# ---------------------------------------------------------

def test_lambda_handler_returns_cached_completed_result(
    fake_table,
    monkeypatch,
):
    fake_table.items[("session-1", "run-1")] = make_item(
        status="COMPLETED",
        triage_result={
            "decision": "AUTO_APPROVE_REFUND",
            "confidence": Decimal("0.95"),
        },
    )

    monkeypatch.setattr(
        handler,
        "_emit_progress",
        lambda **kwargs: None,
    )

    result = handler.lambda_handler(
        {
            "session_id": "session-1",
            "run_id": "run-1",
            "order_id": "order-1",
        },
        None,
    )

    assert result["statusCode"] == 200
    assert result["status"] == "cached_completed"
    assert result["triage_result"]["confidence"] == 0.95


def test_lambda_handler_returns_202_when_run_is_active(
    fake_table,
    monkeypatch,
):
    monkeypatch.setattr(handler.time, "time", lambda: 1000)
    monkeypatch.setattr(
        handler,
        "_emit_progress",
        lambda **kwargs: None,
    )

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        lease_until=1100,
        owner_token="existing-owner",
    )

    result = handler.lambda_handler(
        {
            "session_id": "session-1",
            "run_id": "run-1",
            "order_id": "order-1",
        },
        None,
    )

    assert result["statusCode"] == 202
    assert result["status"] == "IN_PROGRESS"


def test_lambda_handler_completes_successfully(
    fake_table,
    monkeypatch,
):
    monkeypatch.setattr(
        handler,
        "_emit_progress",
        lambda **kwargs: None,
    )

    monkeypatch.setattr(
        handler,
        "_invoke_bedrock_triage",
        lambda **kwargs: {
            "decision": "AUTO_APPROVE_REFUND",
            "category": "DAMAGED_ITEM",
            "confidence": 0.95,
            "reason": "Damaged item",
            "next_action": "Issue refund",
        },
    )

    result = handler.lambda_handler(
        {
            "session_id": "session-1",
            "run_id": "run-1",
            "order_id": "order-1",
            "issue_summary": "Damaged item",
            "order_amount": 50,
        },
        None,
    )

    assert result["statusCode"] == 200
    assert result["status"] == "completed"
    assert result["triage_result"]["decision"] == "AUTO_APPROVE_REFUND"

    record = fake_table.items[("session-1", "run-1")]
    assert record["status"] == "COMPLETED"


def test_lambda_handler_marks_run_failed_when_inference_fails(
    fake_table,
    monkeypatch,
):
    monkeypatch.setattr(
        handler,
        "_emit_progress",
        lambda **kwargs: None,
    )

    def raise_bedrock_error(**kwargs):
        raise RuntimeError("Bedrock unavailable")

    monkeypatch.setattr(
        handler,
        "_invoke_bedrock_triage",
        raise_bedrock_error,
    )

    with pytest.raises(RuntimeError, match="Bedrock unavailable"):
        handler.lambda_handler(
            {
                "session_id": "session-1",
                "run_id": "run-1",
                "order_id": "order-1",
                "issue_summary": "Damaged item",
                "order_amount": 50,
            },
            None,
        )

    record = fake_table.items[("session-1", "run-1")]

    assert record["status"] == "FAILED"
    assert record["error_message"] == "Bedrock unavailable"


def test_lambda_handler_validates_required_identifiers():
    with pytest.raises(ValueError, match="session_id, run_id, and order_id"):
        handler.lambda_handler(
            {
                "session_id": "",
                "run_id": "run-1",
                "order_id": "order-1",
            },
            None,
        )


# ---------------------------------------------------------
# 8. Additional coverage tests
# ---------------------------------------------------------

def test_from_dynamo_converts_list_of_decimals():
    """Covers _from_dynamo list branch (line ~371)."""
    result = handler._from_dynamo({
        "values": [Decimal("1.5"), Decimal("2"), {"nested": Decimal("3.25")}],
    })

    assert result == {
        "values": [1.5, 2, {"nested": 3.25}],
    }


def test_to_dynamo_converts_list_of_floats():
    """Covers _to_dynamo list branch."""
    result = handler._to_dynamo({
        "values": [0.5, 1.25],
    })

    assert result["values"] == [Decimal("0.5"), Decimal("1.25")]


def test_to_decimal_converts_list_of_numbers():
    """Covers _to_decimal list branch."""
    result = handler._to_decimal({
        "values": [0.5, 2, True],
    })

    assert result["values"] == [Decimal("0.5"), Decimal("2"), True]


def test_to_json_safe_converts_list_of_decimals():
    """Covers _to_json_safe list branch."""
    result = handler._to_json_safe({
        "values": [Decimal("0.5"), Decimal("2")],
    })

    assert result["values"] == [0.5, 2]


def test_extend_run_lease_returns_false_on_condition_failure(
    fake_table,
    monkeypatch,
):
    """Covers _extend_run_lease ConditionalCheckFailedException path (line ~439-454)."""
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="new-owner",
        lease_until=1500,
    )

    result = handler._extend_run_lease(
        session_id="session-1",
        run_id="run-1",
        owner_token="old-owner",
        lease_seconds=300,
    )

    assert result is False


def test_extend_run_lease_reraises_non_conditional_error(
    fake_table,
    monkeypatch,
):
    """Covers _extend_run_lease non-conditional ClientError re-raise."""

    def raise_access_denied(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "DynamoDB",
        )

    monkeypatch.setattr(handler.state_table, "update_item", raise_access_denied)

    with pytest.raises(ClientError):
        handler._extend_run_lease(
            session_id="session-1",
            run_id="run-1",
            owner_token="owner-1",
            lease_seconds=300,
        )


def test_persist_completed_run_returns_attributes(fake_table):
    """Covers _persist_completed_run ReturnValues='ALL_NEW' path (line ~475)."""
    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="owner-1",
    )

    record = make_item(
        status="COMPLETED",
        triage_result={"decision": "AUTO_APPROVE_REFUND"},
        order_amount=Decimal("50"),
    )

    result = handler._persist_completed_run(record, "owner-1")

    assert "Attributes" not in result
    assert result["status"] == "COMPLETED"
    assert result["completed_at"] == int(time.time())


def test_invoke_bedrock_strips_plain_backticks(monkeypatch):
    """Covers _invoke_bedrock_triage fence stripping when no 'json' prefix (line ~514)."""

    class FakeBedrock:
        def converse(self, **kwargs):
            return {
                "output": {
                    "message": {
                        "content": [{
                            "text": """```
{
  "decision": "REPLACEMENT_OFFERED",
  "category": "WRONG_ITEM",
  "confidence": 0.8,
  "reason": "Wrong item shipped.",
  "next_action": "Send replacement."
}
```"""
                        }]
                    }
                }
            }

    monkeypatch.setattr(handler, "bedrock", FakeBedrock())

    result = handler._invoke_bedrock_triage(
        order_id="order-1",
        issue_summary="Wrong item",
        order_amount=50,
        prior_runs=[],
    )

    assert result["decision"] == "REPLACEMENT_OFFERED"
    assert result["category"] == "WRONG_ITEM"

def test_claim_run_returns_retry_when_existing_disappears(
    fake_table,
    monkeypatch,
):
    """Covers _claim_run existing is None -> RETRY path (line ~586).

    Simulates the race where put_item fails with ConditionalCheckFailed
    (key exists), but a concurrent delete removes the record before
    get_item runs.
    """
    monkeypatch.setattr(handler.time, "time", lambda: 1000)

    # Pre-populate so put_item raises ConditionalCheckFailedException.
    fake_table.items[("session-1", "run-1")] = make_item(
        status="IN_PROGRESS",
        owner_token="existing-owner",
        lease_until=1100,
    )

    # Simulate the record vanishing between put_item and get_item.
    def get_none(Key, ConsistentRead=False):
        fake_table.get_calls.append({
            "Key": copy.deepcopy(Key),
            "ConsistentRead": ConsistentRead,
        })
        return {}

    monkeypatch.setattr(fake_table, "get_item", get_none)

    result = handler._claim_run("session-1", "run-1", "order-1")

    assert result["claimed"] is False
    assert result["status"] == "RETRY"

def test_mark_run_failed_reraises_non_conditional_error(
    fake_table,
    monkeypatch,
):
    """Covers _mark_run_failed non-conditional ClientError re-raise (line ~669)."""

    def raise_access_denied(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "DynamoDB",
        )

    monkeypatch.setattr(handler.state_table, "update_item", raise_access_denied)

    with pytest.raises(ClientError):
        handler._mark_run_failed(
            "session-1",
            "run-1",
            "owner-1",
            "some error",
        )        