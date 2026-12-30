"""Integration tests for POST /notify with dry_run.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), otel-collector, jaeger, prometheus and lambda.
"""

import json
import secrets

from stack import notify, wait_for_spans


def test_dry_run_validates_without_pushing():
    trace_id = secrets.token_hex(16)

    response = notify({"messages": ["dry run 結合テスト"], "dry_run": True}, trace_id=trace_id)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "message": "Dry run: would send 1 message(s) in 1 batch(es)"
    }
    spans = wait_for_spans(trace_id)
    assert "validate_push_messages" in spans
    assert "push_messages" not in spans


def test_dry_run_returns_validation_error():
    trace_id = secrets.token_hex(16)

    # スタブの validate API は、ボディに __error__ が含まれると 400 を返す
    response = notify({"messages": ["__error__"], "dry_run": True}, trace_id=trace_id)

    assert response["statusCode"] == 400
    spans = wait_for_spans(trace_id)
    assert "validate_push_messages" in spans
    assert "push_messages" not in spans
