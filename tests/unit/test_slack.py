import json
import logging
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from conftest import aws_client
from moto import mock_aws

from nandemo_oshirase import lambda_function
from nandemo_oshirase.lambda_function import (
    RETRY_KEY_TTL_SECONDS,
    SLACK_MAX_TEXT_LENGTH,
    SLACK_POSTING_TTL_SECONDS,
    deliver_slack_messages,
    post_slack_message,
    validate_slack_token,
)

TABLE = "test-retry-keys"
OK = {"statusCode": 200, "body": '{"ok": true}'}
TIMEOUT = {"statusCode": 504, "body": json.dumps({"error": "Slack API timed out"})}


@pytest.fixture
def clock() -> Iterator[list[float]]:
    """time.time() を進められるようにする。"""
    now = [1_800_000_000.0]
    with patch("nandemo_oshirase.lambda_function.time.time", side_effect=lambda: now[0]):
        yield now


@pytest.fixture
def table() -> Iterator[Any]:
    with mock_aws():
        client = aws_client("dynamodb")
        client.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        with (
            patch.object(lambda_function, "_get_dynamodb_client", return_value=client),
            patch.dict(os.environ, {"RETRY_KEY_TABLE_NAME": TABLE}),
        ):
            yield client


@pytest.fixture
def post() -> Iterator[MagicMock]:
    with patch.object(lambda_function, "post_slack_message", return_value=OK) as mock:
        yield mock


@pytest.fixture
def urlopen() -> Iterator[MagicMock]:
    with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock:
        yield mock


def _respond(urlopen: MagicMock, body: str) -> None:
    response = urlopen.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = body.encode()


def _posted(post: MagicMock) -> list[str]:
    return [c.args[0] for c in post.call_args_list]


class TestPostSlackMessage:
    def test_posts_to_channel(self, urlopen):
        _respond(urlopen, '{"ok": true}')

        assert post_slack_message("hello", "xoxb-test", "C1")["statusCode"] == 200

        request = urlopen.call_args.args[0]
        assert request.full_url == "https://slack.com/api/chat.postMessage"
        assert request.get_header("Authorization") == "Bearer xoxb-test"
        assert json.loads(request.data) == {"channel": "C1", "text": "hello", "mrkdwn": False}

    def test_uses_stub_base_url_when_set(self, urlopen):
        _respond(urlopen, '{"ok": true}')
        with patch.dict(os.environ, {"SLACK_API_BASE_URL": "http://stub:3000"}):
            post_slack_message("hello", "xoxb-test", "C1")

        assert urlopen.call_args.args[0].full_url == "http://stub:3000/api/chat.postMessage"

    @pytest.mark.parametrize(
        ("body", "error"),
        [
            ('{"ok": false, "error": "not_in_channel"}', "Slack API error: not_in_channel"),
            ("[]", "Slack API error: invalid response"),
            ("<html>", "Slack API error: invalid response"),
        ],
    )
    def test_error_in_200_response_is_502(self, urlopen, body, error):
        _respond(urlopen, body)

        result = post_slack_message("hello", "xoxb-test", "C1")

        assert result == {"statusCode": 502, "body": json.dumps({"error": error})}

    def test_rate_limit_is_returned_as_is(self, urlopen):
        urlopen.side_effect = HTTPError("url", 429, "Too Many Requests", MagicMock(), None)

        assert post_slack_message("hello", "xoxb-test", "C1") == {
            "statusCode": 429,
            "body": json.dumps({"error": "Too Many Requests"}),
        }

    def test_timeout_is_504(self, urlopen):
        urlopen.side_effect = TimeoutError

        assert post_slack_message("hello", "xoxb-test", "C1") == TIMEOUT

    @pytest.mark.parametrize(("result", "status"), [(OK, "success"), (TIMEOUT, "error")])
    def test_counts_result(self, result, status):
        with (
            patch.object(lambda_function, "_post_slack_api", return_value=result),
            patch.object(lambda_function, "_slack_notification_counter") as counter,
        ):
            post_slack_message("hello", "xoxb-test", "C1")

        counter.add.assert_called_once_with(1, {"status": status})


def test_validate_slack_token_does_not_post(urlopen):
    _respond(urlopen, '{"ok": true}')

    assert validate_slack_token("xoxb-test")["statusCode"] == 200

    request = urlopen.call_args.args[0]
    assert request.full_url == "https://slack.com/api/auth.test"
    assert request.get_header("Authorization") == "Bearer xoxb-test"
    assert json.loads(request.data) == {}


class TestDeliver:
    def test_posts_each_message_in_order(self, post):
        result = deliver_slack_messages(["a", " ", "b"], "token", "C1")

        assert result == {
            "statusCode": 200,
            "body": json.dumps({"message": "Successfully sent 2 message(s)"}),
        }
        assert _posted(post) == ["a", "b"]

    def test_control_characters_are_escaped(self, post):
        deliver_slack_messages(["<!channel> a & b"], "token", "C1")

        assert _posted(post) == ["&lt;!channel&gt; a &amp; b"]

    def test_no_valid_messages_is_400(self, post):
        assert deliver_slack_messages([" "], "token", "C1") == {
            "statusCode": 400,
            "body": json.dumps({"error": "No valid messages to send"}),
        }

    def test_too_long_message_is_400_without_posting_any(self, post):
        messages = ["a", "x" * (SLACK_MAX_TEXT_LENGTH + 1)]

        result = deliver_slack_messages(messages, "token", "C1")

        error = "Message is too long for Slack (max 40000 characters after escaping &, < and >)"
        assert result == {"statusCode": 400, "body": json.dumps({"error": error})}
        post.assert_not_called()

    def test_longest_message_is_posted(self, post):
        text = "x" * SLACK_MAX_TEXT_LENGTH

        assert deliver_slack_messages([text], "token", "C1")["statusCode"] == 200

    def test_failed_message_number_is_logged(self, post, caplog):
        post.side_effect = [OK, TIMEOUT]

        assert deliver_slack_messages(["a", "b", "c"], "token", "C1") == TIMEOUT

        [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert record.args == (2, 3, TIMEOUT)


class TestDryRun:
    def test_validates_token_without_posting(self, post, table):
        with (
            patch.object(lambda_function, "validate_slack_token", return_value=OK) as validate,
            patch.object(lambda_function, "trace") as trace,
        ):
            result = deliver_slack_messages(["a", "b"], "token", "C1", dry_run=True)

        assert result == {
            "statusCode": 200,
            "body": json.dumps({"message": "Dry run: would send 2 message(s)"}),
        }
        validate.assert_called_once_with("token")
        trace.get_current_span.return_value.set_attribute.assert_called_once_with(
            "notify.dry_run", True
        )
        post.assert_not_called()
        assert table.scan(TableName=TABLE)["Count"] == 0

    def test_returns_error_of_invalid_token(self, post):
        error = {"statusCode": 502, "body": '{"error": "Slack API error: invalid_auth"}'}
        with patch.object(lambda_function, "validate_slack_token", return_value=error):
            assert deliver_slack_messages(["a"], "token", "C1", dry_run=True) == error


class TestResend:
    def test_posted_message_is_not_posted_again_within_ttl(self, table, clock, post):
        first = deliver_slack_messages(["a"], "token", "C1")
        clock[0] += RETRY_KEY_TTL_SECONDS - 1

        assert deliver_slack_messages(["a"], "token", "C1") == first
        assert _posted(post) == ["a"]

    def test_posted_again_after_ttl(self, table, clock, post):
        deliver_slack_messages(["a"], "token", "C1")
        clock[0] += RETRY_KEY_TTL_SECONDS
        deliver_slack_messages(["a"], "token", "C1")

        assert _posted(post) == ["a", "a"]

    def test_resend_continues_from_message_with_unknown_result(self, table, clock, post):
        post.side_effect = [OK, TIMEOUT]
        assert deliver_slack_messages(["a", "b", "c"], "token", "C1") == TIMEOUT

        post.side_effect = [OK, OK]
        assert deliver_slack_messages(["a", "b", "c"], "token", "C1")["statusCode"] == 200

        assert _posted(post) == ["a", "b", "b", "c"]

    def test_failed_message_can_be_resent_at_once_and_is_deleted_by_ttl(self, table, clock, post):
        post.return_value = TIMEOUT
        deliver_slack_messages(["a"], "token", "C1")

        # DynamoDB の TTL は、期限が5年より前の項目を消さない
        [item] = table.scan(TableName=TABLE)["Items"]
        assert item["expires_at"]["N"] == str(int(clock[0]))
        assert item["status"]["S"] == "failed"
        post.return_value = OK
        assert deliver_slack_messages(["a"], "token", "C1")["statusCode"] == 200

    def test_same_text_in_one_request_is_posted_each_time(self, table, clock, post):
        deliver_slack_messages(["a", "a"], "token", "C1")

        assert _posted(post) == ["a", "a"]

    def test_same_text_in_another_request_is_posted(self, table, clock, post):
        deliver_slack_messages(["a"], "token", "C1")
        deliver_slack_messages(["a", "b"], "token", "C1")

        assert _posted(post) == ["a", "a", "b"]

    def test_same_request_to_another_channel_is_posted(self, table, clock, post):
        deliver_slack_messages(["a"], "token", "C1")
        deliver_slack_messages(["a"], "token", "C2")

        assert [c.args[2] for c in post.call_args_list] == ["C1", "C2"]

    @pytest.mark.parametrize(
        ("error", "name"),
        [
            (
                ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutItem"),
                "AccessDeniedException",
            ),
            (EndpointConnectionError(endpoint_url="http://x"), "EndpointConnectionError"),
        ],
    )
    def test_dynamodb_error_is_500_without_posting(self, table, post, error, name):
        with patch.object(table, "put_item", side_effect=error):
            result = deliver_slack_messages(["a"], "token", "C1")

        error_body = json.dumps({"error": f"Failed to write to DynamoDB ({name})"})
        assert result == {"statusCode": 500, "body": error_body}
        post.assert_not_called()

    def test_same_request_while_posting_is_503_without_posting(self, table, clock, post):
        results = []

        def resend_while_posting(*_: Any) -> dict[str, Any]:
            results.append(deliver_slack_messages(["a"], "token", "C1"))
            return OK

        post.side_effect = resend_while_posting
        first = deliver_slack_messages(["a"], "token", "C1")

        assert first["statusCode"] == 200
        error = "The same message is being posted by another request"
        assert results == [{"statusCode": 503, "body": json.dumps({"error": error})}]
        assert _posted(post) == ["a"]

    def test_posted_after_interrupted_execution_expires(self, table, clock, post):
        # Lambda が投稿中に強制終了されると、結果は記録されない
        post.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            deliver_slack_messages(["a"], "token", "C1")
        post.side_effect = None

        clock[0] += SLACK_POSTING_TTL_SECONDS - 1
        assert deliver_slack_messages(["a"], "token", "C1")["statusCode"] == 503
        clock[0] += 1
        assert deliver_slack_messages(["a"], "token", "C1")["statusCode"] == 200

    def test_record_error_after_posting_is_success(self, table, post):
        # 失敗を返すと、呼び出し元が再送して二重に投稿される
        error = EndpointConnectionError(endpoint_url="http://x")
        with patch.object(table, "put_item", side_effect=[{}, error]):
            assert deliver_slack_messages(["a"], "token", "C1")["statusCode"] == 200


def test_posting_record_outlives_lambda_timeout():
    # 投稿中に期限が切れると、同じリクエストが二重に投稿される
    main_tf = (Path(__file__).parents[2] / "tf/modules/notify/main.tf").read_text()
    [timeout] = re.findall(r"^  timeout += (\d+)$", main_tf, re.MULTILINE)

    assert int(timeout) < SLACK_POSTING_TTL_SECONDS
