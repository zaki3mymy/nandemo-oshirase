"""名前付きの宛先（POST /notify/{宛先名} と、宛先を付けた定時お知らせ）のテスト"""

import json
import os
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from conftest import aws_client
from moto import mock_aws

from nandemo_oshirase import lambda_function
from nandemo_oshirase.lambda_function import (
    DESTINATION_PATTERN,
    SCHEDULER_EVENT_SOURCE,
    SLACK_MAX_TEXT_LENGTH,
    LineCredentials,
    MissingCredentialError,
    RetryKeyError,
    ScheduledNotificationError,
    lambda_handler,
)

BASE = "/app/nandemo-oshirase/dev"
ENV = {
    "LINE_CHANNEL_TOKEN_PARAM": f"{BASE}/line-channel-token",
    "LINE_USER_ID_PARAM": f"{BASE}/line-user-id",
    "SLACK_BOT_TOKEN_PARAM": f"{BASE}/slack-bot-token",
    "DESTINATION_PARAM_PREFIX": f"{BASE}/destinations",
}
OK = {"statusCode": 200, "body": "{}"}


@pytest.fixture
def ssm() -> Iterator[Any]:
    """moto の SSM に、認証情報と宛先（family は LINE、rss は Slack）を置く。"""
    lambda_function.clear_credentials_cache()
    with mock_aws():
        client = aws_client("ssm")
        for name, value in {
            "line-channel-token": "line-token",
            "line-user-id": "default-user",
            "slack-bot-token": "xoxb-test",
            "destinations/family": json.dumps({"service": "line", "to": "C-family"}),
            "destinations/rss": json.dumps({"service": "slack", "channel": "C-rss"}),
        }.items():
            client.put_parameter(Name=f"{BASE}/{name}", Value=value, Type="SecureString")
        with (
            patch.object(lambda_function, "_get_ssm_client", return_value=client),
            patch.dict(os.environ, ENV, clear=True),
        ):
            yield client
    lambda_function.clear_credentials_cache()


@pytest.fixture
def line() -> Iterator[MagicMock]:
    with patch.object(lambda_function, "push_messages", return_value=OK) as mock:
        yield mock


@pytest.fixture
def slack() -> Iterator[MagicMock]:
    with patch.object(lambda_function, "post_slack_message", return_value=OK) as mock:
        yield mock


def _put_destination(ssm: Any, name: str, value: str) -> None:
    ssm.put_parameter(Name=f"{BASE}/destinations/{name}", Value=value, Type="SecureString")


def _notify(path: str, **body: Any) -> Any:
    event: Any = {
        "httpMethod": "POST",
        "path": path,
        "body": json.dumps({"message": "hello", **body}),
    }
    return lambda_handler(event, None)


def _schedule(**extra: Any) -> Any:
    event: Any = {"source": SCHEDULER_EVENT_SOURCE, "messages": ["hello"], **extra}
    return lambda_handler(event, None)


class TestNotify:
    def test_without_name_sends_to_default_line(self, ssm, line, slack):
        assert _notify("/notify")["statusCode"] == 200

        assert line.call_args.args[1:] == ("line-token", "default-user")
        slack.assert_not_called()

    def test_line_destination(self, ssm, line, slack):
        assert _notify("/notify/family")["statusCode"] == 200

        assert line.call_args.args[1:] == ("line-token", "C-family")
        slack.assert_not_called()

    def test_slack_destination(self, ssm, line, slack):
        result = _notify("/notify/rss")

        assert result == {
            "statusCode": 200,
            "body": json.dumps({"message": "Successfully sent 1 message(s)"}),
        }
        slack.assert_called_once_with("hello", "xoxb-test", "C-rss")
        line.assert_not_called()

    def test_added_destination_is_available_without_waiting_for_cache(self, ssm, line, slack):
        assert _notify("/notify/new")["statusCode"] == 404
        _put_destination(ssm, "new", json.dumps({"service": "slack", "channel": "C-new"}))

        assert _notify("/notify/new")["statusCode"] == 200

    def test_unknown_destination_is_404(self, ssm, line, slack):
        assert _notify("/notify/unknown") == {
            "statusCode": 404,
            "body": json.dumps({"error": "Unknown destination: unknown"}),
        }
        line.assert_not_called()
        slack.assert_not_called()

    @pytest.mark.parametrize("name", ["", "../line-user-id", "a/b", "RSS", "-a", "a" * 33, "rss\n"])
    def test_invalid_name_is_404_without_reading_ssm(self, line, slack, name):
        with patch.object(lambda_function, "_read_ssm_parameters") as read:
            assert _notify(f"/notify/{name}") == {
                "statusCode": 404,
                "body": json.dumps({"error": "Unknown destination: invalid name"}),
            }

        read.assert_not_called()
        line.assert_not_called()
        slack.assert_not_called()

    @pytest.mark.parametrize(
        "settings",
        [
            "C-secret",
            "[]",
            '{"service": "discord", "channel": "C-secret"}',
            '{"service": "slack", "to": "C-secret"}',
            '{"service": "slack", "channel": ""}',
            '{"service": "line", "channel": "C-secret"}',
            '{"service": "line", "to": ""}',
        ],
    )
    def test_broken_settings_are_500_without_leaking_value(
        self, ssm, line, slack, settings, caplog
    ):
        _put_destination(ssm, "broken", settings)

        result = _notify("/notify/broken")

        assert result["statusCode"] == 500
        assert "broken" in result["body"]
        assert "C-secret" not in result["body"] + caplog.text
        line.assert_not_called()
        slack.assert_not_called()

    def test_missing_slack_token_affects_only_slack(self, ssm, line, slack):
        ssm.delete_parameter(Name=f"{BASE}/slack-bot-token")

        assert _notify("/notify/rss")["statusCode"] == 500
        assert _notify("/notify/family")["statusCode"] == 200
        assert _notify("/notify")["statusCode"] == 200

    def test_without_prefix_is_500(self, ssm):
        with patch.dict(os.environ, {"DESTINATION_PARAM_PREFIX": ""}):
            result = _notify("/notify/rss")

        error = "DESTINATION_PARAM_PREFIX environment variable not set"
        assert result == {"statusCode": 500, "body": json.dumps({"error": error})}

    def test_destination_is_set_on_span(self, ssm, slack):
        with patch.object(lambda_function, "trace") as trace:
            _notify("/notify/rss")

        trace.get_current_span.return_value.set_attribute.assert_any_call(
            "notify.destination", "rss"
        )


class TestLocalDestinations:
    ENV = {
        "DESTINATIONS": '{"home": {"service": "line", "to": "U-home"}}',
        "LINE_CHANNEL_TOKEN": "token",
    }

    def test_uses_environment_variable(self):
        with patch.dict(os.environ, self.ENV, clear=True):
            assert lambda_function.resolve_target("home") == LineCredentials("token", "U-home")

    def test_unknown_destination_is_404(self):
        with patch.dict(os.environ, self.ENV, clear=True):
            assert _notify("/notify/other") == {
                "statusCode": 404,
                "body": json.dumps({"error": "Unknown destination: other"}),
            }


class TestScheduled:
    def test_sends_to_destination(self, ssm, line, slack):
        assert _schedule(destination="rss")["statusCode"] == 200

        slack.assert_called_once_with("hello", "xoxb-test", "C-rss")
        line.assert_not_called()

    def test_dry_run_does_not_post(self, ssm, slack):
        with patch.object(lambda_function, "validate_slack_token", return_value=OK) as validate:
            _schedule(destination="rss", dry_run=True)

        validate.assert_called_once_with("xoxb-test")
        slack.assert_not_called()

    @pytest.mark.parametrize("destination", ["unknown", "", 1])
    def test_wrong_destination_raises_without_sending(self, ssm, line, slack, destination):
        with pytest.raises(ScheduledNotificationError, match="destination"):
            _schedule(destination=destination)

        line.assert_not_called()
        slack.assert_not_called()

    def test_broken_settings_raise(self, ssm):
        _put_destination(ssm, "broken", "{}")

        with pytest.raises(ScheduledNotificationError, match="broken"):
            _schedule(destination="broken")


class TestAccountIdIsNotTraced:
    """OTel は、span を抜けた例外のスタックトレースを、つながった例外も含めて送る"""

    ERROR = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "arn:aws:sts::123456789012:x"}},
        "op",
    )

    def test_ssm(self):
        client = MagicMock()
        client.get_parameters.side_effect = self.ERROR
        with (
            patch.object(lambda_function, "_get_ssm_client", return_value=client),
            pytest.raises(MissingCredentialError) as e,
        ):
            lambda_function._read_ssm_parameters(["not-cached"])

        assert "123456789012" not in "".join(traceback.format_exception(e.value))

    def test_dynamodb(self):
        client = MagicMock()
        client.put_item.side_effect = self.ERROR
        with (
            patch.object(lambda_function, "_get_dynamodb_client", return_value=client),
            pytest.raises(RetryKeyError) as e,
        ):
            lambda_function.get_retry_key("table", "key")

        assert "123456789012" not in "".join(traceback.format_exception(e.value))


def test_documented_limits_match_code():
    root = Path(__file__).parents[2]
    openapi = (root / "openapi.yaml").read_text()

    assert f'pattern: "^{DESTINATION_PATTERN.pattern}$"' in openapi
    assert f"{SLACK_MAX_TEXT_LENGTH}文字" in openapi
    assert f"{SLACK_MAX_TEXT_LENGTH:,}文字" in (root / "docs/usage.md").read_text()
