"""Tests for oshirase_cli.main (AWS calls are stubbed with botocore Stubber)."""

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from conftest import aws_client

from oshirase_cli.main import (
    SCHEDULE_ARN_PLACEHOLDER,
    SCHEDULER_EVENT_SOURCE,
    Config,
    Destination,
    DestinationService,
    ReminderService,
    Services,
    build_input,
    build_parser,
    create_services,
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
    ssm: Stubber
    services: Services

    def expect_account(self) -> None:
        self.sts.add_response(
            "get_caller_identity",
            {"Account": ACCOUNT, "UserId": "u", "Arn": f"arn:aws:iam::{ACCOUNT}:user/u"},
        )


@pytest.fixture
def stubs() -> Iterator[Stubs]:
    scheduler, lambda_client = aws_client("scheduler"), aws_client("lambda")
    sts, ssm = aws_client("sts"), aws_client("ssm")
    config = Config(
        env="prod", project="nandemo-oshirase", region="ap-northeast-1", timezone="Asia/Tokyo"
    )
    service = ReminderService(config, scheduler, lambda_client, sts)
    services = Services(service, DestinationService(config, ssm))
    with (
        Stubber(scheduler) as s1,
        Stubber(lambda_client) as s2,
        Stubber(sts) as s3,
        Stubber(ssm) as s4,
    ):
        yield Stubs(service, s1, s2, s3, s4, services)
        s1.assert_no_pending_responses()
        s2.assert_no_pending_responses()
        s3.assert_no_pending_responses()
        s4.assert_no_pending_responses()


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
            [
                "schedule",
                "add",
                "gomi",
                "--weekly",
                "mon",
                "--at",
                "21:00",
                "-m",
                "明日は燃えるゴミです",
            ],
            stubs.services,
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
            ["schedule", "add", "a", "--daily", "--at", "7:30", "-m", "x", "-m", " ", "-m", "y"],
            stubs.services,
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

        assert main(["schedule", "add", "c", "--cron", cron_arg, "-m", "m"], stubs.services) == 0

    def test_conflict(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_client_error("create_schedule", service_error_code="ConflictException")

        code = main(
            ["schedule", "add", "gomi", "--daily", "--at", "21:00", "-m", "x"], stubs.services
        )

        assert code == 1
        assert "既に存在します" in capsys.readouterr().err

    def test_other_aws_error(self, stubs, capsys):
        stubs.expect_account()
        stubs.scheduler.add_client_error(
            "create_schedule", service_error_code="AccessDeniedException", service_message="nope"
        )

        code = main(
            ["schedule", "add", "gomi", "--daily", "--at", "21:00", "-m", "x"], stubs.services
        )

        assert code == 1
        assert "AWSエラー: AccessDeniedException: nope" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["schedule", "add", "ゴミ", "--daily", "--at", "21:00", "-m", "x"], "名前は英数字"),
            (["schedule", "add", "a", "--daily", "-m", "x"], "--at で送信時刻"),
            (["schedule", "add", "a", "--at", "21:00", "-m", "x"], "いずれかを指定"),
            (
                ["schedule", "add", "a", "--cron", "0 8 1 * ? *", "--at", "21:00", "-m", "x"],
                "同時に指定",
            ),
            (
                ["schedule", "add", "a", "--daily", "--at", "21:00", "-m", " "],
                "メッセージを1つ以上",
            ),
        ],
    )
    def test_user_errors(self, stubs, capsys, argv, message):
        assert main(argv, stubs.services) == 1
        assert message in capsys.readouterr().err

    def test_weekly_nth(self, stubs, capsys):
        """--nth は数値として受け取り、cron 式の第N週まで渡す"""
        stubs.expect_account()
        stubs.scheduler.add_response(
            "create_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("shigen", "cron(0 21 ? * 4#2 *)", ["資源ゴミ"]),
        )

        argv = [
            "schedule",
            "add",
            "shigen",
            "--weekly",
            "水",
            "--nth",
            "2",
            "--at",
            "21:00",
            "-m",
            "資源ゴミ",
        ]
        assert main(argv, stubs.services) == 0
        assert "shigen  [有効]  毎月第2水曜 21:00" in capsys.readouterr().out

    def test_value_error_exit_code_2(self, stubs, capsys):
        assert (
            main(["schedule", "add", "a", "--daily", "--at", "25:00", "-m", "x"], stubs.services)
            == 2
        )
        assert "範囲外" in capsys.readouterr().err


class TestParser:
    """コマンドラインの引数の既定値と、必須・選択肢の制約"""

    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("OSHIRASE_ENV", raising=False)
        args = build_parser().parse_args(["schedule", "list"])
        assert (args.env, args.region, args.project, args.timezone) == (
            "prod",
            "ap-northeast-1",
            "nandemo-oshirase",
            "Asia/Tokyo",
        )

    def test_env_from_environment_variable(self, monkeypatch):
        monkeypatch.setenv("OSHIRASE_ENV", "dev")
        assert build_parser().parse_args(["schedule", "list"]).env == "dev"

    @pytest.mark.parametrize("env", ["prod", "dev"])
    def test_env_and_profile_options(self, env):
        args = build_parser().parse_args(["--env", env, "--profile", "me", "schedule", "list"])
        assert (args.env, args.profile) == (env, "me")

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([], id="group-required"),
            pytest.param(["schedule"], id="schedule-command-required"),
            pytest.param(["dest"], id="dest-command-required"),
            pytest.param(["add", "a", "--daily", "--at", "21:00", "-m", "m"], id="no-group"),
            pytest.param(["dest", "add", "rss"], id="dest-target-required"),
            pytest.param(
                ["dest", "add", "rss", "--slack", "C1", "--line", "U1"], id="dest-single-target"
            ),
            pytest.param(["--env", "staging", "schedule", "list"], id="env-choices"),
            pytest.param(
                ["schedule", "add", "a", "--daily", "--at", "21:00"], id="add-message-required"
            ),
            pytest.param(
                [
                    "schedule",
                    "add",
                    "a",
                    "--weekly",
                    "mon",
                    "--nth",
                    "x",
                    "--at",
                    "21:00",
                    "-m",
                    "m",
                ],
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

        argv = [
            "schedule",
            "add",
            "ci",
            "--weekly",
            "mon",
            "--at",
            "21:00",
            "-m",
            "テスト",
            "--dry-run",
        ]
        assert main(argv, stubs.services) == 0
        assert "ci  [有効] [dry run]  毎週月曜 21:00" in capsys.readouterr().out


class TestList:
    def test_empty(self, stubs, capsys):
        stubs.scheduler.add_response("list_schedules", {"Schedules": []}, {"GroupName": GROUP})

        assert main(["schedule", "list"], stubs.services) == 0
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

        assert main(["schedule", "list"], stubs.services) == 0
        out = capsys.readouterr().out
        assert out.index("a  [有効]  毎日 07:30") < out.index("z  [停止中]  毎月第2水曜 21:00")


class TestShow:
    def test_show(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))

        assert main(["schedule", "show", "a"], stubs.services) == 0
        assert "式: cron(30 7 * * ? *)  タイムゾーン: Asia/Tokyo" in capsys.readouterr().out

    def test_dry_run(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"], dry_run=True))

        assert main(["schedule", "show", "a"], stubs.services) == 0
        assert "a  [有効] [dry run]  毎日 07:30" in capsys.readouterr().out

    def test_dry_run_must_be_boolean_true(self, stubs, capsys):
        res = get_response("a", "cron(30 7 * * ? *)", ["朝"])
        res["Target"]["Input"] = json.dumps({"messages": ["朝"], "dry_run": "true"})
        expect_get(stubs, "a", res)

        assert main(["schedule", "show", "a"], stubs.services) == 0
        assert "dry run" not in capsys.readouterr().out

    def test_missing_input_and_timezone(self, stubs, capsys):
        res = get_response("a", "cron(30 7 * * ? *)", [])
        del res["ScheduleExpressionTimezone"]
        del res["Target"]["Input"]
        expect_get(stubs, "a", res)

        assert main(["schedule", "show", "a"], stubs.services) == 0
        assert "a  [有効]  毎日 07:30 (UTC)" in capsys.readouterr().out

    def test_not_found(self, stubs, capsys):
        expect_not_found(stubs, "get_schedule", "a")

        assert main(["schedule", "show", "a"], stubs.services) == 1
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

        assert main(["schedule", "show", "a"], stubs.services) == 0
        assert capsys.readouterr().out.splitlines()[0] == "a  [有効]  毎日 07:30"
        assert main(["schedule", "show", "b"], stubs.services) == 0
        assert capsys.readouterr().out.splitlines()[0] == "b  [有効]  毎日 07:30 (Europe/London)"

    def test_other_error(self, stubs, capsys):
        stubs.scheduler.add_client_error("get_schedule", service_error_code="ThrottlingException")

        assert main(["schedule", "show", "a"], stubs.services) == 1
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

        assert main(["schedule", "update", "gomi", "--at", "20:30"], stubs.services) == 0
        assert "毎週月曜 20:30" in capsys.readouterr().out

    def test_weekly_and_message(self, stubs):
        self._expect_current(stubs)
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 20 ? * TUE *)", ["新しい"]),
        )

        argv = ["schedule", "update", "gomi", "--weekly", "tue", "--at", "20:00", "-m", "新しい"]
        assert main(argv, stubs.services) == 0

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

        assert main(["schedule", "update", "gomi", "-m", "変更"], stubs.services) == 0

    def test_turn_on_dry_run(self, stubs, capsys):
        self._expect_current(stubs)
        stubs.expect_account()
        stubs.scheduler.add_response(
            "update_schedule",
            {"ScheduleArn": "arn"},
            schedule_params("gomi", "cron(0 21 ? * MON *)", ["燃える"], dry_run=True),
        )

        assert main(["schedule", "update", "gomi", "--dry-run"], stubs.services) == 0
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

        assert main(["schedule", "update", "gomi", "--no-dry-run"], stubs.services) == 0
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

        assert main(["schedule", "update", "gomi", "-m", "変更"], stubs.services) == 0

    def test_same_dry_run_is_no_change(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["schedule", "update", "gomi", "--no-dry-run"], stubs.services) == 1
        assert "変更内容がありません" in capsys.readouterr().err

    def test_no_change(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["schedule", "update", "gomi"], stubs.services) == 1
        assert "変更内容がありません" in capsys.readouterr().err

    def test_nth_without_weekly(self, stubs, capsys):
        self._expect_current(stubs)

        assert main(["schedule", "update", "gomi", "--nth", "2"], stubs.services) == 1
        assert "--nth は --weekly" in capsys.readouterr().err

    def test_at_on_custom_cron(self, stubs, capsys):
        expect_get(stubs, "x", get_response("x", "cron(0/5 * * * ? *)", ["m"]))

        assert main(["schedule", "update", "x", "--at", "20:00"], stubs.services) == 1
        assert "--at だけでは変更できません" in capsys.readouterr().err

    def test_not_found(self, stubs, capsys):
        expect_not_found(stubs, "get_schedule", "gomi")

        assert main(["schedule", "update", "gomi", "--at", "20:00"], stubs.services) == 1
        assert "お知らせ 'gomi' が見つかりません" in capsys.readouterr().err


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

        assert main(["schedule", cmd, "a"], stubs.services) == 0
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

        assert main(["schedule", "disable", "a"], stubs.services) == 0


class TestDelete:
    def test_delete(self, stubs, capsys):
        stubs.scheduler.add_response("delete_schedule", {}, {"Name": "a", "GroupName": GROUP})

        assert main(["schedule", "delete", "a"], stubs.services) == 0
        assert "削除しました: a" in capsys.readouterr().out

    def test_not_found(self, stubs, capsys):
        expect_not_found(stubs, "delete_schedule", "a")

        assert main(["schedule", "delete", "a"], stubs.services) == 1
        assert "お知らせ 'a' が見つかりません" in capsys.readouterr().err

    def test_other_error(self, stubs, capsys):
        stubs.scheduler.add_client_error("delete_schedule", service_error_code="ConflictException")

        assert main(["schedule", "delete", "a"], stubs.services) == 1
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

        assert main(["schedule", "send", "a"], stubs.services) == 0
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

        assert main(["schedule", "send", "a"], stubs.services) == 0

    def test_send_failure(self, stubs, capsys):
        expect_get(stubs, "a", get_response("a", "cron(30 7 * * ? *)", ["朝"]))
        self._expect_invoke(stubs, b'{"errorMessage": "boom"}', function_error="Unhandled")

        assert main(["schedule", "send", "a"], stubs.services) == 1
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

        with patch("oshirase_cli.main.create_services", return_value=stubs.services) as create:
            assert main(["--region", "us-east-1", "schedule", "list"]) == 0

        (args,) = create.call_args.args
        assert (args.command, args.region) == ("list", "us-east-1")

    def test_create_services_from_args(self):
        argv = ["--env", "dev", "--profile", "me", "--region", "us-east-1"]
        argv += ["--project", "p", "--timezone", "UTC", "schedule", "list"]

        with patch("boto3.Session") as session:
            session.return_value.client.side_effect = lambda name: f"{name} client"
            services = create_services(build_parser().parse_args(argv))

        session.assert_called_once_with(profile_name="me", region_name="us-east-1")
        config = Config(env="dev", project="p", region="us-east-1", timezone="UTC")
        assert (services.schedule.config, services.destination.config) == (config, config)
        assert services.schedule.scheduler == "scheduler client"
        assert services.schedule.lambda_client == "lambda client"
        assert services.schedule.sts == "sts client"
        assert services.destination.ssm == "ssm client"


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

        assert main(["schedule", "list"], stubs.services) == 1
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

        argv = ["schedule", "add", "a", "--daily", "--at", "21:00", "-m", "x", "--to", "rss"]
        assert main(argv, stubs.services) == 0
        assert "[宛先: rss]" in capsys.readouterr().out

    @pytest.mark.parametrize("name", ["", "RSS", "a/b", "a" * 33])
    def test_invalid_name(self, stubs, capsys, name):
        argv = ["schedule", "add", "a", "--daily", "--at", "21:00", "-m", "x", "--to", name]

        assert main(argv, stubs.services) == 1
        assert "宛先は" in capsys.readouterr().err

    def test_change(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        self._expect_update(stubs, destination="team")

        assert main(["schedule", "update", "a", "--to", "team"], stubs.services) == 0

    def test_back_to_default(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        self._expect_update(stubs)

        assert main(["schedule", "update", "a", "--to-default"], stubs.services) == 0

    @pytest.mark.parametrize(
        "argv", [["schedule", "update", "a", "--dry-run"], ["schedule", "disable", "a"]]
    )
    def test_kept_when_other_item_is_changed(self, stubs, argv):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        changed = {"dry_run": True} if argv[1] == "update" else {"state": "DISABLED"}
        self._expect_update(stubs, destination="rss", **changed)

        assert main(argv, stubs.services) == 0

    def test_send(self, stubs):
        expect_get(stubs, "a", get_response("a", self.EXPR, ["x"], destination="rss"))
        with patch.object(stubs.service.lambda_client, "invoke") as invoke:
            invoke.return_value = {"Payload": io.BytesIO(b"{}")}
            assert main(["schedule", "send", "a"], stubs.services) == 0

        assert json.loads(invoke.call_args.kwargs["Payload"])["destination"] == "rss"


DESTINATION_PATH = "/app/nandemo-oshirase/prod/destinations"
LINE_ID = "C" + "0123456789abcdef" * 2


def expect_put(stubs: Stubs, name: str, settings: dict[str, str], overwrite: bool) -> None:
    stubs.ssm.add_response(
        "put_parameter",
        {"Version": 1},
        {
            "Name": f"{DESTINATION_PATH}/{name}",
            "Value": json.dumps(settings),
            "Type": "SecureString",
            "Overwrite": overwrite,
        },
    )


def expect_schedules(stubs: Stubs, *destinations: str | None) -> None:
    names = [f"s{i}" for i in range(len(destinations))]
    stubs.scheduler.add_response(
        "list_schedules", {"Schedules": [{"Name": n} for n in names]}, {"GroupName": GROUP}
    )
    for name, destination in zip(names, destinations):
        expect_get(
            stubs, name, get_response(name, "cron(0 21 * * ? *)", ["x"], destination=destination)
        )


class TestDestAdd:
    @pytest.mark.parametrize(
        ("option", "target", "settings", "label"),
        [
            ("--slack", "C0123456789", {"service": "slack", "channel": "C0123456789"}, "Slack"),
            ("--line", LINE_ID, {"service": "line", "to": LINE_ID}, "LINE"),
        ],
    )
    def test_add(self, stubs, capsys, option, target, settings, label):
        expect_put(stubs, "rss", settings, overwrite=False)

        assert main(["dest", "add", "rss", option, target], stubs.services) == 0
        assert capsys.readouterr().out == f"追加しました:\nrss  [{label}]  {target}\n"

    def test_existing_destination_is_not_overwritten(self, stubs, capsys):
        stubs.ssm.add_client_error("put_parameter", service_error_code="ParameterAlreadyExists")

        assert main(["dest", "add", "rss", "--slack", "C1"], stubs.services) == 1
        assert "宛先 'rss' は既に存在します" in capsys.readouterr().err

    def test_other_error(self, stubs, capsys):
        stubs.ssm.add_client_error("put_parameter", service_error_code="AccessDeniedException")

        assert main(["dest", "add", "rss", "--slack", "C1"], stubs.services) == 1
        assert "AWSエラー: AccessDeniedException" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["RSS", "--slack", "C1"], "宛先は英小文字"),
            (["rss", "--slack", "#general"], "Slack の送り先は、チャンネル名ではなく"),
            (["rss", "--slack", ""], "Slack の送り先は"),
            (["rss", "--line", "C0123456789"], "LINE の送り先は、U・C・R"),
        ],
    )
    def test_user_errors(self, stubs, capsys, argv, message):
        assert main(["dest", "add", *argv], stubs.services) == 1
        assert message in capsys.readouterr().err


class TestDestUpdate:
    def test_update(self, stubs, capsys):
        name = f"{DESTINATION_PATH}/rss"
        stubs.ssm.add_response("get_parameter", {"Parameter": {"Name": name}}, {"Name": name})
        expect_put(stubs, "rss", {"service": "slack", "channel": "C2"}, overwrite=True)

        assert main(["dest", "update", "rss", "--slack", "C2"], stubs.services) == 0
        out = capsys.readouterr().out
        assert "変更しました（反映まで最長15分" in out
        assert "rss  [Slack]  C2" in out

    def test_not_found_is_not_created(self, stubs, capsys):
        stubs.ssm.add_client_error("get_parameter", service_error_code="ParameterNotFound")

        assert main(["dest", "update", "rss", "--slack", "C2"], stubs.services) == 1
        assert "宛先 'rss' が見つかりません（環境: prod）" in capsys.readouterr().err

    def test_other_error(self, stubs, capsys):
        stubs.ssm.add_client_error("get_parameter", service_error_code="ThrottlingException")

        assert main(["dest", "update", "rss", "--slack", "C2"], stubs.services) == 1
        assert "AWSエラー: ThrottlingException" in capsys.readouterr().err


class TestDestList:
    def _expect_page(self, stubs, values, token=None, next_token=None):
        response: dict[str, Any] = {
            "Parameters": [
                {"Name": f"{DESTINATION_PATH}/{name}", "Value": value}
                for name, value in values.items()
            ]
        }
        params: dict[str, Any] = {"Path": DESTINATION_PATH, "WithDecryption": True}
        if next_token:
            response["NextToken"] = next_token
        if token:
            params["NextToken"] = token
        stubs.ssm.add_response("get_parameters_by_path", response, params)

    def test_empty(self, stubs, capsys):
        self._expect_page(stubs, {})

        assert main(["dest", "list"], stubs.services) == 0
        assert "宛先は登録されていません（環境: prod）" in capsys.readouterr().out

    def test_paginated_and_sorted(self, stubs, capsys):
        slack = json.dumps({"service": "slack", "channel": "C1"})
        line = json.dumps({"service": "line", "to": LINE_ID})
        self._expect_page(stubs, {"team": slack}, next_token="t")
        self._expect_page(stubs, {"family": line}, token="t")

        assert main(["dest", "list"], stubs.services) == 0
        out = capsys.readouterr().out
        assert out == f"family  [LINE]  {LINE_ID}\nteam  [Slack]  C1\n"

    def test_destination_has_its_name(self, stubs):
        self._expect_page(
            stubs,
            {
                "a": json.dumps({"service": "line", "to": LINE_ID}),
                "b": json.dumps({"service": "slack", "channel": "C1"}),
            },
        )

        assert stubs.services.destination.list_all() == [
            ("a", Destination("a", "line", LINE_ID)),
            ("b", Destination("b", "slack", "C1")),
        ]

    @pytest.mark.parametrize(
        "value",
        [
            "{broken",
            "[]",
            '{"service": "mail", "to": "a"}',
            '{"service": "slack", "channel": ""}',
            '{"service": "line", "to": ""}',
        ],
    )
    def test_invalid_settings_do_not_hide_others(self, stubs, capsys, value):
        """手で登録した値が正しくなくても、ほかの宛先は表示する"""
        self._expect_page(stubs, {"a": value, "b": '{"service": "slack", "channel": "C1"}'})

        assert main(["dest", "list"], stubs.services) == 0
        out = capsys.readouterr().out
        assert out == "a  [設定が正しくありません]\nb  [Slack]  C1\n"


class TestDestDelete:
    PARAMS = {"Name": f"{DESTINATION_PATH}/rss"}

    def test_delete(self, stubs, capsys):
        expect_schedules(stubs, None, "team")
        stubs.ssm.add_response("delete_parameter", {}, self.PARAMS)

        assert main(["dest", "delete", "rss"], stubs.services) == 0
        assert "削除しました: rss（反映まで最長15分" in capsys.readouterr().out

    def test_used_destination_is_not_deleted(self, stubs, capsys):
        expect_schedules(stubs, "rss", None, "rss")

        assert main(["dest", "delete", "rss"], stubs.services) == 1
        assert "削除できません: s0, s2" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("ParameterNotFound", "宛先 'rss' が見つかりません"),
            ("AccessDeniedException", "AWSエラー: AccessDeniedException"),
        ],
    )
    def test_errors(self, stubs, capsys, code, message):
        expect_schedules(stubs)
        stubs.ssm.add_client_error("delete_parameter", service_error_code=code)

        assert main(["dest", "delete", "rss"], stubs.services) == 1
        assert message in capsys.readouterr().err
