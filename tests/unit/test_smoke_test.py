import json

from src.agent.handler import lambda_handler


def test_lambda_handler_emits_progress(capsys) -> None:
    response = lambda_handler(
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
    assert response["status"] == "progress_emitted"

    captured = capsys.readouterr()
    event_line = captured.out.strip().splitlines()[-1]
    parsed = json.loads(event_line)
    assert parsed["type"] == "progress"
    assert parsed["step"] == "init_triage"