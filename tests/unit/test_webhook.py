import base64
import json
import logging

import pytest

from nandemo_oshirase.lambda_function import LambdaEvent, handle_webhook


def _event(body: dict) -> LambdaEvent:
    return {"body": json.dumps(body)}


def _event_b64(body: dict) -> LambdaEvent:
    encoded = base64.b64encode(json.dumps(body).encode()).decode()
    return {"body": encoded, "isBase64Encoded": True}


class TestHandleWebhookLogsSourceIds:
    def test_logs_user_event(self, caplog: pytest.LogCaptureFixture):
        event = _event({"events": [{"source": {"type": "user", "userId": "U123"}}]})
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == ["Webhook source: type=user userId=U123"]

    def test_logs_group_event(self, caplog: pytest.LogCaptureFixture):
        event = _event(
            {"events": [{"source": {"type": "group", "groupId": "C456", "userId": "U789"}}]}
        )
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == ["Webhook source: type=group groupId=C456 userId=U789"]

    def test_logs_room_event(self, caplog: pytest.LogCaptureFixture):
        event = _event(
            {"events": [{"source": {"type": "room", "roomId": "R111", "userId": "U222"}}]}
        )
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == ["Webhook source: type=room roomId=R111 userId=U222"]

    def test_logs_unknown_source_type(self, caplog: pytest.LogCaptureFixture):
        event = _event({"events": [{"source": {"type": "future_type"}}]})
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == [
            "Webhook source: type=future_type source={'type': 'future_type'}"
        ]

    def test_logs_event_without_source(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(_event({"events": [{}]}))
        assert caplog.messages == ["Webhook source: type=unknown source={'type': 'unknown'}"]

    def test_decodes_base64_encoded_body(self, caplog: pytest.LogCaptureFixture):
        event = _event_b64({"events": [{"source": {"type": "user", "userId": "U999"}}]})
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == ["Webhook source: type=user userId=U999"]

    def test_logs_multiple_events(self, caplog: pytest.LogCaptureFixture):
        event = _event(
            {
                "events": [
                    {"source": {"type": "user", "userId": "U001"}},
                    {"source": {"type": "group", "groupId": "C002", "userId": "U003"}},
                    {"source": {"type": "room", "roomId": "R004", "userId": "U005"}},
                ]
            }
        )
        with caplog.at_level(logging.INFO, logger="nandemo_oshirase.lambda_function"):
            handle_webhook(event)
        assert caplog.messages == [
            "Webhook source: type=user userId=U001",
            "Webhook source: type=group groupId=C002 userId=U003",
            "Webhook source: type=room roomId=R004 userId=U005",
        ]

    def test_logs_warning_on_empty_body(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="nandemo_oshirase.lambda_function"):
            handle_webhook({})
        assert caplog.messages == ["Webhook received empty body"]

    def test_logs_warning_on_invalid_json(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="nandemo_oshirase.lambda_function"):
            handle_webhook({"body": "not-json"})
        assert caplog.messages == [
            "Webhook received invalid JSON: Expecting value: line 1 column 1 (char 0)"
        ]


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_event({"events": [{"source": {"type": "user", "userId": "U1"}}]}), id="user"),
        pytest.param({}, id="empty-body"),
        pytest.param({"body": "not-json"}, id="invalid-json"),
        pytest.param(_event({"events": []}), id="empty-events"),
        pytest.param(_event({}), id="without-events"),
    ],
)
def test_always_returns_200(event: LambdaEvent):
    """LINE プラットフォームには、どんなリクエストでも 200 を返す"""
    assert handle_webhook(event) == {"statusCode": 200, "body": json.dumps({"message": "ok"})}


@pytest.mark.parametrize(
    "body",
    [
        [],
        123,
        None,
        {"events": "abc"},
        {"events": None},
        {"events": ["abc"]},
        {"events": [{"source": "abc"}]},
        {"events": [{"source": None}]},
    ],
)
def test_unexpected_structure_is_ignored(caplog, body):
    """LINE 以外から形の違うデータが届いても、例外にせず警告だけを残す"""
    with caplog.at_level(logging.INFO):
        result = handle_webhook({"body": json.dumps(body)})

    assert result == {"statusCode": 200, "body": json.dumps({"message": "ok"})}
    assert caplog.messages == ["Webhook received unexpected structure"]
