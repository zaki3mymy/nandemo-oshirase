import json
import os
from http.client import IncompleteRead, RemoteDisconnected
from unittest.mock import MagicMock, call, patch

import pytest

from nandemo_oshirase import lambda_function
from nandemo_oshirase.lambda_function import (
    API_TIMEOUT_SECONDS,
    LineMessage,
    push_messages,
    validate_push_messages,
)


class TestPushMessages:
    def test_push_messages_uses_stub_base_url_when_set(self):
        messages: list[LineMessage] = [{"type": "text", "text": "Hello"}]

        with (
            patch.dict(os.environ, {"LINE_API_BASE_URL": "http://stub:3000"}),
            patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen,
        ):
            mock_response = MagicMock()
            mock_response.status = 200
            mock_response.read.return_value = b"{}"
            mock_response.__enter__ = MagicMock(return_value=mock_response)
            mock_response.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_response

            result = push_messages(messages, "test_token", "test_user_id")

            assert result["statusCode"] == 200
            request = mock_urlopen.call_args[0][0]
            assert request.full_url == "http://stub:3000/v2/bot/message/push"

    def test_push_messages_success(self):
        messages: list[LineMessage] = [{"type": "text", "text": "Hello"}]

        with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.status = 200
            mock_response.read.return_value = b'{"sentMessages": [{"id": "1"}]}'
            mock_response.__enter__ = MagicMock(return_value=mock_response)
            mock_response.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_response

            result = push_messages(messages, "test_token", "test_user_id")

            assert result == {"statusCode": 200, "body": '{"sentMessages": [{"id": "1"}]}'}
            mock_urlopen.assert_called_once()

            call_args = mock_urlopen.call_args
            request = call_args[0][0]
            assert request.full_url == "https://api.line.me/v2/bot/message/push"
            assert request.get_header("Authorization") == "Bearer test_token"
            assert request.get_header("Content-type") == "application/json"

            body = json.loads(request.data.decode("utf-8"))
            assert body["to"] == "test_user_id"
            assert body["messages"] == messages

    def test_push_messages_multiple(self):
        messages: list[LineMessage] = [
            {"type": "text", "text": "Hello"},
            {"type": "text", "text": "World"},
        ]

        with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.status = 200
            mock_response.read.return_value = b"{}"
            mock_response.__enter__ = MagicMock(return_value=mock_response)
            mock_response.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_response

            result = push_messages(messages, "test_token", "test_user_id")

            assert result["statusCode"] == 200

            call_args = mock_urlopen.call_args
            request = call_args[0][0]
            body = json.loads(request.data.decode("utf-8"))
            assert body["messages"] == messages

    def test_push_messages_api_error(self):
        messages: list[LineMessage] = [{"type": "text", "text": "Hello"}]

        with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen:
            from urllib.error import HTTPError

            mock_urlopen.side_effect = HTTPError(
                url="https://api.line.me/v2/bot/message/push",
                code=400,
                msg="Bad Request",
                hdrs=MagicMock(),
                fp=MagicMock(read=lambda: b'{"message": "Invalid request"}'),
            )

            result = push_messages(messages, "test_token", "test_user_id")

            expected = {"statusCode": 400, "body": json.dumps({"error": "Bad Request"})}
            assert result == expected

    def test_push_messages_connection_error(self):
        messages: list[LineMessage] = [{"type": "text", "text": "Hello"}]

        with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen:
            from urllib.error import URLError

            mock_urlopen.side_effect = URLError("Connection refused")

            result = push_messages(messages, "test_token", "test_user_id")

            expected = {"statusCode": 502, "body": json.dumps({"error": "Connection refused"})}
            assert result == expected

    @pytest.mark.parametrize(
        ("stops_at", "error", "status", "message"),
        [
            ("waiting for the response", TimeoutError("timed out"), 504, "LINE API timed out"),
            ("reading the body", TimeoutError("timed out"), 504, "LINE API timed out"),
            ("waiting for the response", RemoteDisconnected("closed"), 502, "closed"),
            ("reading the body", ConnectionResetError("reset"), 502, "reset"),
            ("reading the body", IncompleteRead(b"{}"), 502, "IncompleteRead(2 bytes read)"),
        ],
    )
    def test_push_messages_returns_error_when_connection_fails_after_sending(
        self, stops_at, error, status, message
    ):
        messages: list[LineMessage] = [{"type": "text", "text": "Hello"}]

        with patch("nandemo_oshirase.lambda_function.urllib.request.urlopen") as mock_urlopen:
            if stops_at == "reading the body":
                response = mock_urlopen.return_value.__enter__.return_value
                response.read.side_effect = error
                mock_urlopen.return_value.__exit__.return_value = False
            else:
                mock_urlopen.side_effect = error

            result = push_messages(messages, "test_token", "test_user_id")

        assert result == {"statusCode": status, "body": json.dumps({"error": message})}
        assert mock_urlopen.call_args.kwargs["timeout"] == API_TIMEOUT_SECONDS

    @pytest.mark.parametrize(
        ("code", "status"),
        [(199, "error"), (200, "success"), (299, "success"), (300, "error"), (500, "error")],
    )
    def test_counts_result(self, code, status):
        result = {"statusCode": code, "body": "{}"}
        with (
            patch.object(lambda_function, "_post_line_api", return_value=result),
            patch.object(lambda_function, "_notification_counter") as counter,
        ):
            push_messages([{"type": "text", "text": "Hello"}], "token", "user")

        counter.add.assert_called_once_with(1, {"status": status})


def test_batch_message_count_is_set_on_span():
    messages: list[LineMessage] = [{"type": "text", "text": t} for t in ("a", "b")]
    with (
        patch.object(lambda_function, "_post_line_api", return_value={"statusCode": 200}),
        patch.object(lambda_function, "trace") as trace,
    ):
        push_messages(messages, "token", "user")
        validate_push_messages(messages, "token")

    assert trace.get_current_span.return_value.set_attribute.mock_calls == [
        call("line.batch_message_count", 2),
        call("line.batch_message_count", 2),
    ]
