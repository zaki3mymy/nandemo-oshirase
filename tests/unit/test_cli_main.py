"""Tests for oshirase_cli.main (AWS calls are stubbed with botocore Stubber)."""

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from oshirase_cli.main import (
    SCHEDULE_ARN_PLACEHOLDER,
    SCHEDULER_EVENT_SOURCE,
    Config,
    ReminderService,
    build_input,
    build_parser,
    main,
)

ACCOUNT = "123456789012"
GROUP = "prod-nandemo-oshirase-reminders"
FUNCTION_ARN = f"arn:aws:lambda:ap-northeast-1:{ACCOUNT}:function:prod-nandemo-oshirase-function"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/prod-nandemo-oshirase-scheduler-role"


@dataclass
class Stubs:
    service: ReminderService
    scheduler: Stubber
    lambda_: Stubber
    sts: Stubber

    def expect_account(self) -> None:
        self.sts.add_response(
            "get_caller_identity",
            {"Account": ACCOUNT, "UserId": "u", "Arn": f"arn:aws:iam::{ACCOUNT}:user/u"},
        )


def _client(name: str) -> Any:
    return boto3.client(
        name,
        region_name="ap-northeast-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


@pytest.fixture
def stubs() -> Iterator[Stubs]:
    scheduler, lambda_client, sts = _client("scheduler"), _client("lambda"), _client("sts")
    config = Config(
        env="prod", project="nandemo-oshirase", region="ap-northeast-1", timezone="Asia/Tokyo"
    )
    service = ReminderService(config, scheduler, lambda_client, sts)
    with Stubber(scheduler) as s1, Stubber(lambda_client) as s2, Stubber(sts) as s3:
        yield Stubs(service, s1, s2, s3)
        s1.assert_no_pending_responses()
        s2.assert_no_pending_responses()
        s3.assert_no_pending_responses()


def input_json(messages: list[str], dry_run: bool = False, destination: str | None = None) -> str:
    payload: dict[str, Any] = {
        "source": SCHEDULER_EVENT_SOURCE,
        "messages": messages,
        "schedule_arn": SCHEDULE_ARN_PLACEHOLDER,
    }
    if dry_run:
        payload["dry_run"] = True
    if destination is not None:
        payload["destination"] = destination
    return json.dumps(payload, ensure_ascii=False)


def schedule_params(
    name: str,
    expr: str,
    messages: list[str],
    state: str = "ENABLED",
    dry_run: bool = False,
    destination: str | None = None,
) -> dict[str, Any]:
    return {
        "Name": name,
        "GroupName": GROUP,
        "ScheduleExpression": expr,
        "ScheduleExpressionTimezone": "Asia/Tokyo",
        "State": state,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": {
            "Arn": FUNCTION_ARN,
            "RoleArn": ROLE_ARN,
            "Input": input_json(messages, dry_run, destination),
            "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
        },
    }


def get_response(
    name: str,
    expr: str,
    messages: list[str],
    state: str = "ENABLED",
    dry_run: bool = False,
    destination: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "Name": name,
        "GroupName": GROUP,
        "ScheduleExpression": expr,
        "ScheduleExpressionTimezone": "Asia/Tokyo",
        "State": state,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": {
            "Arn": FUNCTION_ARN,
            "RoleArn": ROLE_ARN,
            "Input": input_json(messages, dry_run, destination),
        },
    }
    res.update(overrides)
    return res


def expect_get(stubs: Stubs, name: str, response: dict[str, Any]) -> None:
    stubs.scheduler.add_response("get_schedule", response, {"Name": name, "GroupName": GROUP})


def expect_not_found(stubs: Stubs, method: str, name: str) -> None:
    stubs.scheduler.add_client_error(
        method,
        service_error_code="ResourceNotFoundException",
        expected_params={"Name": name, "GroupName": GROUP},
    )


class TestAdd:
    def test_weekly(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["明日は燃えるゴミです"]),
        )

        code = main(
            ["add", "gomi", "--weekly", "mon", "--at", "21:00", "-m", "明日は燃えるゴミです"],
            stubs.service,
        )

        assert code == 0
        out = capsys.readouterr().out
        assert "追加しました" in out
        assert "gomi  [有効]  毎週月曜 21:00" in out
        assert "明日は燃えるゴミです" in out

    def test_multiple_messages_and_blank_removed(self, stubs):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", "cron(30 7 * * ? *)", ["x", "y"]),
        )

        code = main(
            ["add", "a", "--daily", "--at", "7:30", "-m", "x", "-m", " ", "-m", "y"],
            stubs.service,
        )

        assert code == 0

    @pytest.mark.parametrize("cron_arg", ["0 8 1 * ? *", "cron(0 8 1 * ? *)"])
    def test_cron(self, stubs, cron_arg):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("c", "cron(0 8 1 * ? *)", ["m"]),
        )

        assert main(["add", "c", "--cron", cron_arg, "-m", "m"], stubs.service) == 0

    def test_conflict(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_client_error("create_schedule", service_error_code="ConflictException")

        code = main(["add", "gomi", "--daily", "--at", "21:00", "-m", "x"], stubs.service)

        assert code == 1
        assert "既に存在します" in capsys.readouterr().err

    def test_other_aws_error(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_client_error(
            "create_schedule", service_error_code="AccessDeniedException", service_message="nope"
        )

        code = main(["add", "gomi", "--daily", "--at", "21:00", "-m", "x"], stubs.service)

        assert code == 1
        assert "AWSエラー: AccessDeniedException: nope" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["add", "ゴミ", "--daily", "--at", "21:00", "-m", "x"], "名前は英数字"),
            (["add", "a", "--daily", "-m", "x"], "--at で送信時刻"),
            (["add", "a", "--at", "21:00", "-m", "x"], "いずれかを指定"),
            (["add", "a", "--cron", "0 8 1 * ? *", "--at", "21:00", "-m", "x"], "同時に指定"),
            (["add", "a", "--daily", "--at", "21:00", "-m", " "], "メッセージを1つ以上"),
        ],
    )
    def test_user_errors(self, stubs, capsys, argv, message):
        assert main(argv, stubs.service) == 1
        assert message in capsys.readouterr().err

    def test_weekly_nth(self, stubs, capsys):
        """--nth は数値として受け取り、cron 式の第N週まで渡す"""
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("shigen", "cron(0 21 ? * 4#2 *)", ["資源ゴミ"]),
        )

        argv = ["add", "shigen", "--weekly", "水", "--nth", "2", "--at", "21:00", "-m", "資源ゴミ"]
        assert main(argv, stubs.service) == 0
        assert "shigen  [有効]  毎月第2水曜 21:00" in capsys.readouterr().out

    def test_value_error_exit_code_2(self, stubs, capsys):
        assert main(["add", "a", "--daily", "--at", "25:00", "-m", "x"], stubs.service) == 2
        assert "範囲外" in capsys.readouterr().err


class TestParser:
    """コマンドラインの引数の既定値と、必須・選択肢の制約"""

    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("OSHIRASE_ENV", raising=False)
        args = build_parser().parse_args(["list"])
        assert (args.env, args.region, args.project, args.timezone) == (
            "prod",
            "ap-northeast-1",
            "nandemo-oshirase",
            "Asia/Tokyo",
        )

    def test_env_from_environment_variable(self, monkeypatch):
        monkeypatch.setenv("OSHIRASE_ENV", "dev")
        assert build_parser().parse_args(["list"]).env == "dev"

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([], id="command-required"),
            pytest.param(["--env", "staging", "list"], id="env-choices"),
            pytest.param(["add", "a", "--daily", "--at", "21:00"], id="add-message-required"),
            pytest.param(
                ["add", "a", "--weekly", "mon", "--nth", "x", "--at", "21:00", "-m", "m"],
                id="nth-must-be-int",
            ),
        ],
    )
    def test_rejected_by_parser(self, argv, capsys):
        with pytest.raises(SystemExit) as excinfo:
            build_parser().parse_args(argv)
        assert excinfo.value.code == 2
        assert "error:" in capsys.readouterr().err


class TestAddDryRun:
    def test_dry_run(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("ci", "cron(0 21 ? * MON *)", ["テスト"], dry_run=True),
        )

        argv = ["add", "ci", "--weekly", "mon", "--at", "21:00", "-m", "テスト", "--dry-run"]
        assert main(argv, stubs.service) == 0
        assert "ci  [有効] [dry run]  毎週月曜 21:00" in capsys.readouterr().out


class TestList:
    def test_empty(self, stubs, capsys):
        stubs.scheduler.add_response("list_schedules", {"Schedules": []}, {"GroupName": GROUP})

        assert main(["list"], stubs.service) == 0
        assert "登録されていません" in capsys.readouterr().out

    def test_paginated_and_sorted(self, stubs, capsys):
        stubs.scheduler.add_response(
            "list_schedules",
            {"Schedules": [{"Name": "z"}], "NextToken": "t"},
            {"GroupName": GROUP},
        )
        stubs.scheduler.add_response(
            "list_schedules", {"Schedules": [{"Name": "a"}]}, {"GroupName": GROUP, "NextToken": "t"}
        )
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))
        expect_get(
            stubs,
            "z",
            get_response("z", "cron(0 21 ? * 4#2 *)", ["夜"], state="DISABLED"),
        )

        assert main(["list"], stubs.service) == 0
        out = capsys.readouterr().out
        assert out.index("a  [有効]  毎日 07:30") < out.index("z  [停止中]  毎月第2水曜 21:00")


class TestShow:
    def test_show(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))

        assert main(["show", "a"], stubs.service) == 0
        assert "式: cron(30 7 * * ? *)  タイムゾーン: Asia/Tokyo" in capsys.readouterr().out

    def test_dry_run(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"], dry_run=True))

        assert main(["show", "a"], stubs.service) == 0
        assert "a  [有効] [dry run]  毎日 07:30" in capsys.readouterr().out

    def test_dry_run_must_be_boolean_true(self, stubs, capsys):
        res = get_response("a", "cron(30 7 * * ? *)", ["朝"])
        res["Target"]["Input"] = json.dumps({"messages": ["朝"], "dry_run": "true"})
        expect_get(stubs, "a", res)

        assert main(["show", "a"], stubs.service) == 0
        assert "dry run" not in capsys.readouterr().out

    def test_missing_input_and_timezone(self, stubs, capsys):
        res = get_response("a", "cron(30 7 * * ? *)", [])
        del res["ScheduleExpressionTimezone"]
        del res["Target"]["Input"]
        expect_get(stubs, "a", res)

        assert main(["show", "a"], stubs.service) == 0
        assert "a  [有効]  毎日 07:30 (UTC)" in capsys.readouterr().out

    def test_not_found(self, stubs, capsys):
        expect_not_found(stubs, "get_schedule", "a")

        assert main(["show", "a"], stubs.service) == 1
        assert "お知らせ 'a' が見つかりません" in capsys.readouterr().err

    def test_default_timezone_is_not_shown(self, stubs, capsys):
        """既定のタイムゾーン（Asia/Tokyo）は表示せず、それ以外は表示する"""
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))
        expect_get(
            stubs,
            "b",
            get_response(
                "b", "cron(30 7 * * ? *)", ["朝"], ScheduleExpressionTimezone="Europe/London"
            ),
        )

        assert main(["show", "a"], stubs.service) == 0
        assert capsys.readouterr().out.splitlines()[0] == "a  [有効]  毎日 07:30"
        assert main(["show", "b"], stubs.service) == 0
        assert capsys.readouterr().out.splitlines()[0] == "b  [有効]  毎日 07:30 (Europe/London)"

    def test_other_error(self, stubs, capsys):
        stubs.scheduler.add_client_error("get_schedule", service_error_code="ThrottlingException")

        assert main(["show", "a"], stubs.service) == 1
        assert "ThrottlingException" in capsys.readouterr().err


class TestUpdate:
    def _expect_current(self, stubs):
        expect_get(stubs, "gomi", get_response("gomi", "cron(0 21 ? * MON *)", ["燃える"]))

    def test_at_only(self, stubs, capsys):
        self._expect_current(stubs)
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(30 20 ? * MON *)", ["燃える"]),
        )

        assert main(["update", "gomi", "--at", "20:30"], stubs.service) == 0
        assert "毎週月曜 20:30" in capsys.readouterr().out

    def test_weekly_and_message(self, stubs):
        self._expect_current(stubs)
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 20 ? * TUE *)", ["新しい"]),
        )

        argv = ["update", "gomi", "--weekly", "tue", "--at", "20:00", "-m", "新しい"]
        assert main(argv, stubs.service) == 0

    def test_keeps_disabled_state(self, stubs):
        expect_get(
            stubs,
            "gomi",
            get_response("gomi", "cron(0 21 ? * MON *)", ["燃える"], state="DISABLED"),
        )
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["変更"], state="DISABLED"),
        )

        assert main(["update", "gomi", "-m", "変更"], stubs.service) == 0

    def test_turn_on_dry_run(self, stubs, capsys):
        self._expect_current(stubs)
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["燃える"], dry_run=True),
        )

        assert main(["update", "gomi", "--dry-run"], stubs.service) == 0
        assert "[dry run]" in capsys.readouterr().out

    def test_turn_off_dry_run(self, stubs, capsys):
        expect_get(
            stubs,
            "gomi",
            get_response("gomi", "cron(0 21 ? * MON *)", ["燃える"], dry_run=True),
        )
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["燃える"]),
        )

        assert main(["update", "gomi", "--no-dry-run"], stubs.service) == 0
        assert "[dry run]" not in capsys.readouterr().out

    def test_keeps_dry_run(self, stubs):
        expect_get(
            stubs,
            "gomi",
            get_response("gomi", "cron(0 21 ? * MON *)", ["燃える"], dry_run=True),
        )
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["変更"], dry_run=True),
        )

        assert main(["update", "gomi", "-m", "変更"], stubs.service) == 0

    def test_same_dry_run_is_no_change(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["update", "gomi", "--no-dry-run"], stubs.service) == 1
        assert "変更内容がありません" in capsys.readouterr().err

    def test_no_change(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["update", "gomi"], stubs.service) == 1
        assert "変更内容がありません" in capsys.readouterr().err

    def test_nth_without_weekly(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["update", "gomi", "--nth", "2"], stubs.service) == 1
        assert "--nth は --weekly" in capsys.readouterr().err

    def test_at_on_custom_cron(self, stubs, capsys):
        expect_get(stubs, "x", get_response("x", "cron(0/5 * * * ? *)", ["m"]))

        assert main(["update", "x", "--at", "20:00"], stubs.service) == 1
        assert "--at だけでは変更できません" in capsys.readouterr().err

    def test_not_found(self, stubs):
        expect_not_found(stubs, "get_schedule", "gomi")

        assert main(["update", "gomi", "--at", "20:00"], stubs.service) == 1


class TestEnableDisable:
    @pytest.mark.parametrize(
        ("cmd", "before", "after", "label"),
        [
            ("disable", "ENABLED", "DISABLED", "停止しました"),
            ("enable", "DISABLED", "ENABLED", "有効にしました"),
        ],
    )
    def test_toggle(self, stubs, capsys, cmd, before, after, label):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"], state=before))
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", "cron(30 7 * * ? *)", ["朝"], state=after),
        )

        assert main([cmd, "a"], stubs.service) == 0
        assert label in capsys.readouterr().out

    def test_keeps_dry_run(self, stubs):
        expect_get(
            stubs,
            "a",
            get_response("a", "cron(30 7 * * ? *)", ["朝"], state="ENABLED", dry_run=True),
        )
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", "cron(30 7 * * ? *)", ["朝"], state="DISABLED", dry_run=True),
        )

        assert main(["disable", "a"], stubs.service) == 0


class TestDelete:
    def test_delete(self, stubs, capsys):
        stubs.scheduler.add_response("delete_schedule", {}, {"Name": "a", "GroupName": GROUP})

        assert main(["delete", "a"], stubs.service) == 0
        assert "削除しました: a" in capsys.readouterr().out

    def test_not_found(self, stubs, capsys):
        expect_not_found(stubs, "delete_schedule", "a")

        assert main(["delete", "a"], stubs.service) == 1
        assert "お知らせ 'a' が見つかりません" in capsys.readouterr().err

    def test_other_error(self, stubs, capsys):
        stubs.scheduler.add_client_error("delete_schedule", service_error_code="ConflictException")

        assert main(["delete", "a"], stubs.service) == 1
        assert "AWSエラー: ConflictException" in capsys.readouterr().err


class TestSend:
    def _expect_invoke(
        self,
        stubs,
        body: bytes,
        function_error: str | None = None,
        payload: Any = ANY,
    ):
        response: dict[str, Any] = {
            "StatusCode": 200,
            "Payload": StreamingBody(io.BytesIO(body), len(body)),
        }
        if function_error:
            response["FunctionError"] = function_error
        stubs.lambda_.add_response(
            "invoke",
            response,
            {
                "FunctionName": "prod-nandemo-oshirase-function",
                "InvocationType": "RequestResponse",
                "Payload": payload,
            },
        )

    def test_send(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))
        self._expect_invoke(stubs, b'{"statusCode": 200}')

        assert main(["send", "a"], stubs.service) == 0
        assert '送信しました: {"statusCode": 200}' in capsys.readouterr().out

    def test_send_dry_run(self, stubs):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"], dry_run=True))
        payload = {
            "source": SCHEDULER_EVENT_SOURCE,
            "messages": ["朝"],
            "schedule_arn": "manual:a",
            "dry_run": True,
        }
        self._expect_invoke(
            stubs,
            b'{"statusCode": 200}',
            payload=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )

        assert main(["send", "a"], stubs.service) == 0

    def test_send_failure(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))
        self._expect_invoke(stubs, b'{"errorMessage": "boom"}', function_error="Unhandled")

        assert main(["send", "a"], stubs.service) == 1
        assert "送信に失敗しました" in capsys.readouterr().err


class TestServiceDefaults:
    """dry_run を指定しないときは、dry run にしない"""

    def test_build_input_without_dry_run(self):
        assert json.loads(build_input(["朝"])) == json.loads(input_json(["朝"]))

    def test_add_without_dry_run(self, stubs):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", "cron(30 7 * * ? *)", ["朝"]),
        )

        reminder = stubs.service.add("a", "cron(30 7 * * ? *)", ["朝"])

        assert reminder.dry_run is False


class TestCreateService:
    def test_main_creates_service_from_args(self, stubs, capsys):
        """service を渡さないときは、引数から作ったサービスを使う"""
        stubs.scheduler.add_response("list_schedules", {"Schedules": []}, {"GroupName": GROUP})

        with patch("oshirase_cli.main.create_service", return_value=stubs.service) as create:
            assert main(["--region", "us-east-1", "list"]) == 0

        (args,) = create.call_args.args
        assert (args.command, args.region) == ("list", "us-east-1")


class TestAccountIdCached:
    def test_sts_called_once(self, stubs):
        stubs.expect_account()

        assert stubs.service.role_arn == ROLE_ARN
        assert stubs.service.function_arn == FUNCTION_ARN


class TestBotoCoreError:
    def test_no_credentials(self, stubs, capsys, monkeypatch):
        from botocore.exceptions import NoCredentialsError

        def raise_no_credentials():
            raise NoCredentialsError()

        monkeypatch.setattr(stubs.service, "list_all", raise_no_credentials)

        assert main(["list"], stubs.service) == 1
        assert "認証情報" in capsys.readouterr().err


class TestDestination:
    EXPR = "cron(0 21 * * ? *)"

    def _expect_update(self, stubs: Stubs, **params: Any) -> None:
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", self.EXPR, ["x"], **params),
        )

    def test_add(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("a", self.EXPR, ["x"], destination="rss"),
        )

        argv = ["add", "a", "--daily", "--at", "21:00", "-m", "x", "--to", "rss"]
        assert main(argv, stubs.service) == 0
        assert "[宛先: rss]" in capsys.readouterr().out

    @pytest.mark.parametrize("name", ["", "RSS", "a/b", "a" * 33])
    def test_invalid_name(self, stubs, capsys, name):
        argv = ["add", "a", "--daily", "--at", "21:00", "-m", "x", "--to", name]

        assert main(argv, stubs.service) == 1
        assert "宛先は" in capsys.readouterr().err

    def test_change(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        self._expect_update(stubs, destination="team")

        assert main(["update", "a", "--to", "team"], stubs.service) == 0

    def test_back_to_default(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        self._expect_update(stubs)

        assert main(["update", "a", "--to-default"], stubs.service) == 0

    @pytest.mark.parametrize("argv", [["update", "a", "--dry-run"], ["disable", "a"]])
    def test_kept_when_other_item_is_changed(self, stubs, argv):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        changed = {"dry_run": True} if argv[0] == "update" else {"state": "DISABLED"}
        self._expect_update(stubs, destination="rss", **changed)

        assert main(argv, stubs.service) == 0

    def test_send(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        with patch.object(stubs.service.lambda_client, "invoke") as invoke:
            invoke.return_value = {"Payload": io.BytesIO(b"{}")}
            assert main(["send", "a"], stubs.service) == 0

        assert json.loads(invoke.call_args.kwargs["Payload"])["destination"] == "rss"
