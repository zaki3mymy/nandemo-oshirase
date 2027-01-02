"""Integration tests for POST /notify/{destination}.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), dynamodb, dynamodb-init, otel-collector, jaeger and lambda.
The destinations are defined by DESTINATIONS in podman-compose.yml.
"""

import json
import secrets
import uuid

import pytest
from stack import STUB_LOGS_URL, get_json, invoke, notify, wait_for_spans


def _invoke(destination: str, message: str, trace_id: str | None = None, **body: bool) -> dict:
    return notify({"message": message, **body}, f"/notify/{destination}", trace_id)


def _invoke_scheduled(messages: list[str]) -> dict:
    return invoke(
        {
            "source": "nandemo-oshirase.scheduler",
            "messages": messages,
            "destination": "test-slack",
        }
    )


def _slack_posts(marker: str) -> list[dict]:
    """Return the chat.postMessage payloads containing marker that the stub received, in order."""
    logs = get_json(STUB_LOGS_URL, {"Authorization": "Bearer local"})
    logs.sort(key=lambda log: log["timestampMs"])
    return [
        json.loads(log["request"]["body"])
        for log in logs
        if log["request"]["urlPath"] == "/api/chat.postMessage" and marker in log["request"]["body"]
    ]


@pytest.mark.parametrize(
    ("destination", "span"), [("test-line", "push_messages"), ("test-slack", "post_slack_message")]
)
def test_sends_to_destination(destination, span):
    trace_id = secrets.token_hex(16)

    response = _invoke(destination, f"宛先の結合テスト {uuid.uuid4()}", trace_id)

    assert response["statusCode"] == 200
    assert span in wait_for_spans(trace_id)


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
    spans = wait_for_spans(trace_id)
    assert "handle_notify" in spans
    assert "post_slack_message" not in spans


def test_slack_dry_run():
    marker = str(uuid.uuid4())

    response = _invoke("test-slack", f"dry run {marker}", dry_run=True)

    assert json.loads(response["body"]) == {"message": "Dry run: would send 1 message(s)"}
    assert _slack_posts(marker) == []


def test_slack_error_is_502():
    # スタブは、ボディに __error__ が含まれると、Slack と同じく 200 で ok: false を返す
    response = _invoke("test-slack", f"__error__ {uuid.uuid4()}")

    assert response == {
        "statusCode": 502,
        "body": json.dumps({"error": "Slack API error: channel_not_found"}),
    }


def test_unknown_destination_is_404():
    assert _invoke("unknown", "hello")["statusCode"] == 404
