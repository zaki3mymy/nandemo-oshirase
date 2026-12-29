"""Contract tests between the oshirase CLI and the Lambda for scheduled events.

The CLI builds the event that EventBridge Scheduler passes to the Lambda
(Target.Input). If the two sides disagree on its shape, scheduled notifications
silently fall through to the /notify handler and fail, so check that the event the
CLI builds is handled by the Lambda as a scheduled notification.
"""

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from nandemo_oshirase import lambda_function
from oshirase_cli import main as cli

ENV = {"LINE_CHANNEL_TOKEN": "test_token", "LINE_USER_ID": "test_user"}
SCHEDULE_ARN = "arn:aws:scheduler:ap-northeast-1:123456789012:schedule/g/gomi"


def scheduler_event(
    messages: list[str], dry_run: bool = False, destination: str | None = None
) -> Any:
    """Return the event the Lambda receives for a schedule created by the CLI.

    EventBridge Scheduler replaces the context attribute placeholder in the input
    with the actual schedule ARN before invoking the target.
    """
    raw = cli.build_input(messages, dry_run=dry_run, destination=destination).replace(
        cli.SCHEDULE_ARN_PLACEHOLDER, SCHEDULE_ARN
    )
    return json.loads(raw)


def test_event_source_constants_match():
    assert cli.SCHEDULER_EVENT_SOURCE == lambda_function.SCHEDULER_EVENT_SOURCE


def test_cli_input_is_recognized_as_scheduled_event():
    assert lambda_function.is_scheduled_event(scheduler_event(["明日は燃えるゴミです"]))


def test_cli_input_is_delivered_by_scheduled_handler():
    event = scheduler_event(["明日は燃えるゴミです", "資源ごみも"])

    with patch.dict(os.environ, ENV, clear=True):
        with (
            patch.object(lambda_function, "push_messages") as mock_push,
            patch.object(
                lambda_function, "handle_notify", side_effect=AssertionError("not scheduled")
            ),
        ):
            mock_push.return_value = {"statusCode": 200, "body": "{}"}
            result = lambda_function.lambda_handler(event, None)

    assert result["statusCode"] == 200
    mock_push.assert_called_once_with(
        [
            {"type": "text", "text": "明日は燃えるゴミです"},
            {"type": "text", "text": "資源ごみも"},
        ],
        "test_token",
        "test_user",
        retry_key=None,
    )


def test_cli_input_passes_schedule_arn_to_lambda():
    event = scheduler_event(["hello"])

    assert event["schedule_arn"] == SCHEDULE_ARN


def test_cli_dry_run_input_is_validated_without_sending():
    event = scheduler_event(["hello"], dry_run=True)

    with patch.dict(os.environ, ENV, clear=True):
        with (
            patch.object(lambda_function, "push_messages") as mock_push,
            patch.object(lambda_function, "validate_push_messages") as mock_validate,
        ):
            mock_validate.return_value = {"statusCode": 200, "body": "{}"}
            result = lambda_function.lambda_handler(event, None)

    assert result["statusCode"] == 200
    mock_push.assert_not_called()
    mock_validate.assert_called_once_with([{"type": "text", "text": "hello"}], "test_token")


def test_cli_input_without_dry_run_has_no_dry_run_key():
    assert "dry_run" not in scheduler_event(["hello"])


def test_destination_patterns_match():
    assert cli.DESTINATION_PATTERN == lambda_function.DESTINATION_PATTERN


def test_cli_destination_is_used_by_lambda():
    event = scheduler_event(["hello"], destination="rss")
    env = {
        "DESTINATIONS": '{"rss": {"service": "slack", "channel": "C1"}}',
        "SLACK_BOT_TOKEN": "xoxb-test",
    }

    with patch.dict(os.environ, env, clear=True):
        with patch.object(lambda_function, "post_slack_message") as mock_post:
            mock_post.return_value = {"statusCode": 200, "body": "{}"}
            lambda_function.lambda_handler(event, None)

    mock_post.assert_called_once_with("hello", "xoxb-test", "C1")


@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        (cli.Destination("rss", "slack", "C1"), lambda_function.SlackTarget("xoxb-test", "C1")),
        (cli.Destination("rss", "line", "U1"), lambda_function.LineCredentials("test_token", "U1")),
    ],
)
def test_destination_saved_by_cli_is_read_by_lambda(destination, expected):
    env = ENV | {
        "DESTINATIONS": json.dumps({"rss": json.loads(destination.to_json())}),
        "SLACK_BOT_TOKEN": "xoxb-test",
    }

    with patch.dict(os.environ, env, clear=True):
        assert lambda_function.resolve_target("rss") == expected


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_destination_path_matches_terraform(env):
    tf = Path(__file__).parents[2] / "tf"
    module = (tf / "modules/notify/main.tf").read_text()
    variables = (tf / f"envs/{env}/variables.tf").read_text()
    suffix = re.search(r'destination_parameter_prefix\s*=\s*"\$\{[^}]+\}(.*?)"', module)
    prefix = re.search(r'"(/app/.*?)"', variables)
    config = cli.Config(env, "nandemo-oshirase", "ap-northeast-1", "Asia/Tokyo")

    assert suffix and prefix
    assert config.destination_path == prefix[1] + suffix[1]


def test_destination_cache_minutes_match():
    assert cli.DESTINATION_CACHE_MINUTES * 60 == lambda_function.CREDENTIALS_CACHE_TTL_SECONDS
