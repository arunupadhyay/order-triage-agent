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
