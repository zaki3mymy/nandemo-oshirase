"""Integration tests for POST /notify/{destination}.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), dynamodb, dynamodb-init, otel-collector, jaeger and lambda.
The destinations are defined by DESTINATIONS in podman-compose.yml.
"""

import json
import secrets
import time
import urllib.error
import urllib.request
import uuid

import pytest

LAMBDA_URL = "http://localhost:9000/2015-03-31/functions/function/invocations"
JAEGER_URL = "http://localhost:16686"
STUB_LOGS_URL = "http://localhost:3001/mockoon-admin/logs?limit=100"


def _invoke(destination: str, message: str, trace_id: str | None = None, **body: bool) -> dict:
    traceparent = f"00-{trace_id or secrets.token_hex(16)}-00f067aa0ba902b7-01"
    return _invoke_lambda(
        {
            "httpMethod": "POST",
            "path": f"/notify/{destination}",
            "headers": {"x-api-key": "test", "traceparent": traceparent},
            "body": json.dumps({"message": message, **body}),
        }
    )


def _invoke_scheduled(messages: list[str]) -> dict:
    return _invoke_lambda(
        {
            "source": "nandemo-oshirase.scheduler",
            "messages": messages,
            "destination": "test-slack",
        }
    )


def _invoke_lambda(event: dict) -> dict:
    req = urllib.request.Request(
        LAMBDA_URL, data=json.dumps(event).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read())


def _slack_posts(marker: str) -> list[dict]:
    """Return the chat.postMessage payloads containing marker that the stub received, in order."""
    req = urllib.request.Request(STUB_LOGS_URL, headers={"Authorization": "Bearer local"})
    with urllib.request.urlopen(req, timeout=5) as res:
        logs = json.loads(res.read())
    logs.sort(key=lambda log: log["timestampMs"])
    return [
        json.loads(log["request"]["body"])
        for log in logs
        if log["request"]["urlPath"] == "/api/chat.postMessage" and marker in log["request"]["body"]
    ]


def _span_names(trace_id: str, timeout: int = 15) -> set[str]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{JAEGER_URL}/api/traces/{trace_id}", timeout=5) as res:
                data = json.loads(res.read())
            if data["data"]:
                return {span["operationName"] for span in data["data"][0]["spans"]}
        except urllib.error.HTTPError:
            pass  # まだ Jaeger に届いていない
        time.sleep(1)
    return set()


@pytest.mark.parametrize(
    ("destination", "span"), [("test-line", "push_messages"), ("test-slack", "post_slack_message")]
)
def test_sends_to_destination(destination, span):
    trace_id = secrets.token_hex(16)

    response = _invoke(destination, f"宛先の結合テスト {uuid.uuid4()}", trace_id)

    assert response["statusCode"] == 200
    assert span in _span_names(trace_id)


def test_slack_receives_channel_and_escaped_text():
    marker = str(uuid.uuid4())

    response = _invoke("test-slack", f"<!channel> *A* & B {marker}")

    assert response["statusCode"] == 200
    assert _slack_posts(marker) == [
        {
            "channel": "C-test",
            "text": f"&lt;!channel&gt; *A* &amp; B {marker}",
            "mrkdwn": False,
        }
    ]


def test_scheduled_messages_are_posted_to_slack_in_order():
    marker = str(uuid.uuid4())

    response = _invoke_scheduled([f"1 {marker}", f"2 {marker}"])

    assert response["statusCode"] == 200
    assert [(post["channel"], post["text"]) for post in _slack_posts(marker)] == [
        ("C-test", f"1 {marker}"),
        ("C-test", f"2 {marker}"),
    ]


def test_scheduled_slack_error_fails_invocation():
    # 非同期の呼び出しは戻り値が捨てられるので、例外にならないと Lambda がリトライしない
    response = _invoke_scheduled([f"__error__ {uuid.uuid4()}"])

    assert response["errorType"] == "ScheduledNotificationError"
    assert "channel_not_found" in response["errorMessage"]


def test_slack_message_is_not_posted_again():
    message = f"再送の結合テスト {uuid.uuid4()}"
    trace_id = secrets.token_hex(16)

    first = _invoke("test-slack", message)

    assert first["statusCode"] == 200
    assert _invoke("test-slack", message, trace_id) == first
    span_names = _span_names(trace_id)
    assert "handle_notify" in span_names
    assert "post_slack_message" not in span_names


def test_slack_dry_run():
    response = _invoke("test-slack", "dry run", dry_run=True)

    assert json.loads(response["body"]) == {"message": "Dry run: would send 1 message(s)"}


def test_slack_error_is_502():
    # スタブは、ボディに __error__ が含まれると、Slack と同じく 200 で ok: false を返す
    response = _invoke("test-slack", f"__error__ {uuid.uuid4()}")

    assert response == {
        "statusCode": 502,
        "body": json.dumps({"error": "Slack API error: channel_not_found"}),
    }


def test_unknown_destination_is_404():
    assert _invoke("unknown", "hello")["statusCode"] == 404
