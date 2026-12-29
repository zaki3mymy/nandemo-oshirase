"""Integration tests for POST /notify/{destination}.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), dynamodb, dynamodb-init and lambda.
The destinations are defined by DESTINATIONS in podman-compose.yml.
"""

import json
import urllib.request
import uuid

import pytest

LAMBDA_URL = "http://localhost:9000/2015-03-31/functions/function/invocations"


def _invoke(destination: str, message: str, **body: bool) -> dict:
    event = json.dumps(
        {
            "httpMethod": "POST",
            "path": f"/notify/{destination}",
            "headers": {"x-api-key": "test"},
            "body": json.dumps({"message": message, **body}),
        }
    ).encode()
    req = urllib.request.Request(
        LAMBDA_URL, data=event, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read())


@pytest.mark.parametrize("destination", ["test-line", "test-slack"])
def test_sends_and_resends_to_destination(destination):
    message = f"宛先の結合テスト {uuid.uuid4()}"

    first = _invoke(destination, message)

    assert first["statusCode"] == 200
    assert _invoke(destination, message) == first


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
