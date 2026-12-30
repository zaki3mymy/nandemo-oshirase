"""Integration tests for the retry key (X-Line-Retry-Key) stored in DynamoDB Local.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), dynamodb, dynamodb-init, otel-collector, jaeger, prometheus and lambda.
"""

import json
import secrets
import uuid

from stack import notify, wait_for_spans


def test_resend_reuses_retry_key():
    body = {"messages": [f"再送キー結合テスト {uuid.uuid4()}"]}

    first_trace, second_trace = secrets.token_hex(16), secrets.token_hex(16)
    first = notify(body, trace_id=first_trace)
    second = notify(body, trace_id=second_trace)

    assert first["statusCode"] == 200
    assert second == first
    for trace_id, reused in ((first_trace, False), (second_trace, True)):
        [tags] = wait_for_spans(trace_id)["get_retry_key"]
        assert tags["line.retry_key_reused"] is reused


def test_already_accepted_by_line_is_success():
    # スタブの push API は、ボディに __already_sent__ が含まれると 409 を返す
    response = notify({"messages": [f"__already_sent__ {uuid.uuid4()}"]})

    assert response == {
        "statusCode": 200,
        "body": json.dumps({"message": "Successfully sent 1 message(s)"}),
    }
