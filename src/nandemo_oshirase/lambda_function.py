import base64
import hashlib
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, NotRequired, TypedDict, TypeIs

from opentelemetry import metrics, trace
from opentelemetry.logs import get_logger_provider
from opentelemetry.sdk.logs import LoggerProvider

logger = logging.getLogger(__name__)
_log_level = logging.getLevelNamesMapping().get(
    os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO
)
logger.setLevel(_log_level)

# LINE API・Slack API から応答がないときに打ち切る時間。Lambda のタイムアウトで強制終了されると、
# エラーのログも失敗の件数も残らないため。接続や受信の1回ごとにかかり、
# リクエスト全体の上限ではないので、遅い応答が何バッチも続くと、Lambda のタイムアウトに達しうる
API_TIMEOUT_SECONDS = 10
# 実行の終わりにログを flush するときに待つ最大の時間。送り先は同じ実行環境の Collector（localhost）
LOG_FLUSH_TIMEOUT_MILLIS = 5000
# Slack はこれより長いメッセージを、エラーにせずに切り捨てる
SLACK_MAX_TEXT_LENGTH = 40000
# 宛先の名前。oshirase CLI（oshirase_cli.main.DESTINATION_PATTERN）と一致させること
DESTINATION_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

_tracer = trace.get_tracer("nandemo_oshirase")
_meter = metrics.get_meter("nandemo_oshirase")

_notification_counter = _meter.create_counter(
    "line.notifications.sent",
    unit="1",
    description="Number of LINE notifications sent",
)
_slack_notification_counter = _meter.create_counter(
    "slack.notifications.sent",
    unit="1",
    description="Number of Slack notifications sent",
)
_batch_count_histogram = _meter.create_histogram(
    "line.messages.batch_count",
    unit="1",
    description="Number of batches per request",
)


class LambdaEvent(TypedDict):
    body: NotRequired[str | None]
    isBase64Encoded: NotRequired[bool]
    httpMethod: NotRequired[str]
    path: NotRequired[str]


class ScheduledEvent(TypedDict):
    """Event sent by EventBridge Scheduler via direct Lambda invocation."""

    source: str
    messages: list[str]
    schedule_arn: NotRequired[str]
    # True のときは送信しない（CD の発火テスト用。oshirase schedule add --dry-run で作る）
    dry_run: NotRequired[bool]
    # 宛先の名前（oshirase schedule add --to で付ける）。無いときは既定の LINE の宛先に送る
    destination: NotRequired[str]


class LambdaResponse(TypedDict):
    statusCode: int
    body: str
    headers: NotRequired[dict[str, str]]


class LineMessage(TypedDict):
    type: str
    text: str


SCHEDULER_EVENT_SOURCE = "nandemo-oshirase.scheduler"


class ScheduledNotificationError(Exception):
    """Raised when a scheduled notification cannot be delivered.

    Scheduled invocations are asynchronous, so the return value is discarded.
    Raising makes the failure visible to Lambda (retry / Errors metric).
    """


@dataclass(frozen=True, slots=True)
class NotifyRequest:
    messages: list[str]
    # True のときは送信しない（デプロイ後の動作確認用）
    dry_run: bool = False


def is_dry_run(data: Mapping[str, Any]) -> bool:
    """Return True only if ``dry_run`` is the JSON boolean ``true``.

    文字列の "true" などは dry run として扱わない。
    """
    return data.get("dry_run") is True


class WebhookSource(TypedDict):
    type: str
    userId: NotRequired[str]
    groupId: NotRequired[str]
    roomId: NotRequired[str]


class WebhookEvent(TypedDict):
    source: NotRequired[WebhookSource]


class WebhookBody(TypedDict):
    events: NotRequired[list[WebhookEvent]]


def is_str_list(value: object) -> TypeIs[list[str]]:
    """Return True only if ``value`` is a list whose items are all str.

    外から届いた値は、型注釈が list[str] でも中身は分からないので、入口でこれを使って確かめる。
    """
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def is_webhook_body(value: object) -> TypeIs[WebhookBody]:
    """Return True only if ``value`` has the structure that handle_webhook reads.

    /webhook は誰でも呼び出せるので、形の違うデータが届いてもエラーにならないよう確かめる。
    """
    if not isinstance(value, dict):
        return False
    events = value.get("events", [])
    return isinstance(events, list) and all(
        isinstance(event, dict) and isinstance(event.get("source", {}), dict) for event in events
    )


def parse_request(event: LambdaEvent) -> NotifyRequest:
    body = event.get("body")
    if not body:
        raise ValueError("Invalid JSON: empty body")

    if event.get("isBase64Encoded"):
        logger.debug("Decoding Base64-encoded body")
        body = base64.b64decode(body).decode("utf-8")

    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object")

    if "message" in data:
        messages = [data["message"]]
    elif "messages" in data:
        messages = data["messages"]
    else:
        raise ValueError("No message or messages key found")

    # 文字列も1文字ずつ取り出せるので、確かめないと "abc" が3通のメッセージとして送られる
    if not is_str_list(messages):
        raise ValueError("'message' must be a string and 'messages' must be a list of strings")
    logger.info("Parsed %d message(s) from request", len(messages))

    return NotifyRequest(messages=messages, dry_run=is_dry_run(data))


def validate_messages(messages: list[str]) -> list[str]:
    validated = [msg for msg in messages if msg.strip()]
    skipped = len(messages) - len(validated)
    if skipped:
        logger.warning("Skipped %d empty message(s)", skipped)
    return validated


def format_line_messages(messages: list[str]) -> list[LineMessage]:
    return [{"type": "text", "text": msg} for msg in messages]


def split_into_batches(messages: list[LineMessage], batch_size: int = 5) -> list[list[LineMessage]]:
    if not messages:
        return []
    return [messages[i : i + batch_size] for i in range(0, len(messages), batch_size)]


def _post_json(
    api_name: str,
    base_url: str,
    path: str,
    payload: dict[str, Any],
    token: str,
    extra_headers: dict[str, str] | None = None,
) -> LambdaResponse:
    """POST a JSON payload to an API with a bearer token.

    API のエラーは statusCode と {"error": reason} に変換して返す（例外にはしない）。
    """
    url = f"{base_url}{path}"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        **(extra_headers or {}),
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        # data を渡すと urllib は POST で送るので、method を変えても振る舞いは同じ（明示のため）
        method="POST",  # pragma: no mutate
    )

    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            status = response.status
            response_body = response.read().decode("utf-8")
            logger.info("%s %s responded with status %d", api_name, path, status)
            return {"statusCode": status, "body": response_body}
    except urllib.error.HTTPError as e:
        logger.error("%s %s error: status=%d reason=%s", api_name, path, e.code, e.reason)
        return {"statusCode": e.code, "body": json.dumps({"error": e.reason})}
    except urllib.error.URLError as e:
        logger.error("%s %s connection error: %s", api_name, path, e.reason)
        return {"statusCode": 502, "body": json.dumps({"error": str(e.reason)})}
    # 接続した後のタイムアウトや切断は、URLError に包まれない。相手が受け付けたかは分からない
    except TimeoutError:
        logger.error("%s %s timed out", api_name, path)
        return {"statusCode": 504, "body": json.dumps({"error": f"{api_name} timed out"})}
    except (OSError, http.client.HTTPException) as e:
        logger.error("%s %s connection lost: %s", api_name, path, e)
        return {"statusCode": 502, "body": json.dumps({"error": str(e)})}


def _post_line_api(
    path: str,
    payload: dict[str, Any],
    channel_token: str,
    extra_headers: dict[str, str] | None = None,
) -> LambdaResponse:
    base_url = os.environ.get("LINE_API_BASE_URL", "https://api.line.me")
    return _post_json("LINE API", base_url, path, payload, channel_token, extra_headers)


def _post_slack_api(method: str, payload: dict[str, Any], bot_token: str) -> LambdaResponse:
    """POST to the Slack Web API.

    Slack は失敗しても HTTP 200 で {"ok": false, "error": "..."} を返すので、502 に変換する。
    """
    base_url = os.environ.get("SLACK_API_BASE_URL", "https://slack.com")
    result = _post_json("Slack API", base_url, f"/api/{method}", payload, bot_token)
    if result["statusCode"] != 200:
        return result

    try:
        data = json.loads(result["body"])
    except json.JSONDecodeError:
        # dict 以外なら何でも「invalid response」になるので、値を変えても振る舞いは同じ
        data = None  # pragma: no mutate
    if isinstance(data, dict) and data.get("ok") is True:
        return result
    reason = data.get("error") if isinstance(data, dict) else "invalid response"
    logger.error("Slack API %s failed: %s", method, reason)
    return {"statusCode": 502, "body": json.dumps({"error": f"Slack API error: {reason}"})}


@_tracer.start_as_current_span("push_messages")
def push_messages(
    messages: list[LineMessage], channel_token: str, user_id: str, retry_key: str | None = None
) -> LambdaResponse:
    """Send messages to LINE Messaging API.

    retry_key を渡すと X-Line-Retry-Key ヘッダーに付ける。同じ再送キーのリクエストを
    LINE がすでに受け付けていたときは、LINE は送信せずに 409 を返す。
    """
    # このバッチ（最大 batch_size 件）に含まれるメッセージ数。リクエスト全体の総数ではない。
    trace.get_current_span().set_attribute("line.batch_message_count", len(messages))

    logger.info("Sending %d message(s) to LINE API (user_id=%s)", len(messages), user_id)
    result = _post_line_api(
        "/v2/bot/message/push",
        {"to": user_id, "messages": messages},
        channel_token,
        {"X-Line-Retry-Key": retry_key} if retry_key else None,
    )
    if 200 <= result["statusCode"] < 300:
        status = "success"
    elif result["statusCode"] == 409 and retry_key:
        status = "duplicate"
    else:
        status = "error"
    _notification_counter.add(len(messages), {"status": status})
    return result


@_tracer.start_as_current_span("validate_push_messages")
def validate_push_messages(messages: list[LineMessage], channel_token: str) -> LambdaResponse:
    """Validate message objects with the LINE validate API, without sending them.

    チャネルアクセストークンとメッセージの形式を確認できる。送り先（user_id）は確認できない。
    """
    trace.get_current_span().set_attribute("line.batch_message_count", len(messages))

    logger.info("Validating %d message(s) with LINE API", len(messages))
    return _post_line_api("/v2/bot/message/validate/push", {"messages": messages}, channel_token)


def escape_slack_text(text: str) -> str:
    """Escape the characters that Slack treats as control characters.

    エスケープしないと、<!channel> などがメンションになり、LINE と同じ文面で届かない。
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@_tracer.start_as_current_span("post_slack_message")
def post_slack_message(text: str, bot_token: str, channel: str) -> LambdaResponse:
    result = _post_slack_api(
        "chat.postMessage",
        # 呼び出し元は宛先のサービスを知らないので、* や _ を装飾にせず、LINE と同じ文字で表示する
        {"channel": channel, "text": text, "mrkdwn": False},
        bot_token,
    )
    status = "success" if result["statusCode"] == 200 else "error"
    _slack_notification_counter.add(1, {"status": status})
    return result


@_tracer.start_as_current_span("validate_slack_token")
def validate_slack_token(bot_token: str) -> LambdaResponse:
    """Check the bot token without posting. チャンネルに投稿できるかは確認できない。"""
    return _post_slack_api("auth.test", {}, bot_token)


@_tracer.start_as_current_span("handle_webhook")
def handle_webhook(event: LambdaEvent) -> LambdaResponse:
    """Handle POST /webhook: log source IDs from LINE webhook events."""
    body = event.get("body")
    if not body:
        logger.warning("Webhook received empty body")
        return {"statusCode": 200, "body": json.dumps({"message": "ok"})}

    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")

    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        logger.warning("Webhook received invalid JSON: %s", e)
        return {"statusCode": 200, "body": json.dumps({"message": "ok"})}
    if not is_webhook_body(data):
        logger.warning("Webhook received unexpected structure")
        return {"statusCode": 200, "body": json.dumps({"message": "ok"})}

    for webhook_event in data.get("events", []):
        source: WebhookSource = webhook_event.get("source", {"type": "unknown"})
        source_type = source.get("type")
        if source_type == "user":
            logger.info("Webhook source: type=user userId=%s", source.get("userId"))
        elif source_type == "group":
            logger.info(
                "Webhook source: type=group groupId=%s userId=%s",
                source.get("groupId"),
                source.get("userId"),
            )
        elif source_type == "room":
            logger.info(
                "Webhook source: type=room roomId=%s userId=%s",
                source.get("roomId"),
                source.get("userId"),
            )
        else:
            logger.info("Webhook source: type=%s source=%s", source_type, source)

    return {"statusCode": 200, "body": json.dumps({"message": "ok"})}


@_tracer.start_as_current_span("serve_docs")
def serve_docs() -> LambdaResponse:
    html_path = os.path.join(os.path.dirname(__file__), "docs.html")
    with _tracer.start_as_current_span("open_file"):
        with open(html_path) as f:
            html = f.read()
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html"},
        "body": html,
    }


class LineCredentials(NamedTuple):
    channel_token: str
    user_id: str


class SlackTarget(NamedTuple):
    bot_token: str
    channel: str


class MissingCredentialError(Exception):
    pass


class ParameterNotFoundError(MissingCredentialError):
    pass


class UnknownDestinationError(Exception):
    pass


class InvalidDestinationError(Exception):
    pass


# SSM から読んだ値のキャッシュの有効期限。SSM の値を更新したとき、
# デプロイし直さなくてもこの時間が経てば新しい値に切り替わる。
CREDENTIALS_CACHE_TTL_SECONDS = 15 * 60

_CREDENTIAL_SOURCES = {
    "channel_token": ("LINE_CHANNEL_TOKEN", "LINE_CHANNEL_TOKEN_PARAM"),
    "user_id": ("LINE_USER_ID", "LINE_USER_ID_PARAM"),
    "slack_bot_token": ("SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN_PARAM"),
}

_ssm_client: Any = None
_ssm_cache: dict[str, tuple[str, float]] = {}


def _create_boto3_client(service: str) -> Any:
    """Create a boto3 client in its own span (boto3 is provided by the Lambda runtime).

    初回の import boto3 とクライアントの作成は、コールドスタートでは数秒かかることがある。
    それを呼び出し元の span（SSM や DynamoDB の処理）の時間と区別できるよう、別の span にする。
    クライアントはキャッシュするので、この span はコールドスタートのあとの最初の呼び出しでだけ出る。
    """
    with _tracer.start_as_current_span(f"create_{service}_client"):
        import boto3

        return boto3.client(service)


def _get_ssm_client() -> Any:
    global _ssm_client
    if _ssm_client is None:
        _ssm_client = _create_boto3_client("ssm")
    return _ssm_client


def clear_credentials_cache() -> None:
    _ssm_cache.clear()


def _read_ssm_parameters(names: list[str]) -> dict[str, str]:
    """Read SecureString parameters from SSM, using the in-memory cache."""
    now = time.monotonic()
    result: dict[str, str] = {}
    for name in names:
        cached = _ssm_cache.get(name)
        if cached and now < cached[1]:
            result[name] = cached[0]
    missing = [name for name in names if name not in result]
    if not missing:
        return result

    from botocore.exceptions import BotoCoreError, ClientError

    with _tracer.start_as_current_span("load_parameters_from_ssm"):
        try:
            response = _get_ssm_client().get_parameters(Names=missing, WithDecryption=True)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "Unknown")
            # つなげると、トレースに送られるスタックトレースに、アカウント ID を含む ARN が入る
            raise MissingCredentialError(f"Failed to read parameters from SSM ({code})") from None
        except BotoCoreError as e:
            raise MissingCredentialError(
                f"Failed to read parameters from SSM ({type(e).__name__})"
            ) from e

    if response.get("InvalidParameters"):
        raise ParameterNotFoundError(
            f"SSM parameter not found: {', '.join(response['InvalidParameters'])}"
        )

    expires_at = now + CREDENTIALS_CACHE_TTL_SECONDS
    for param in response["Parameters"]:
        _ssm_cache[param["Name"]] = (param["Value"], expires_at)
        result[param["Name"]] = param["Value"]
    logger.info("Loaded %d parameter(s) from SSM", len(response["Parameters"]))
    return result


def _load_credentials(*fields: str) -> dict[str, str]:
    """Resolve the credentials in ``_CREDENTIAL_SOURCES``.

    Each value is taken from its environment variable (e.g. ``LINE_CHANNEL_TOKEN``) if set,
    otherwise read from the SSM parameter named by the other one
    (e.g. ``LINE_CHANNEL_TOKEN_PARAM``).

    Raises MissingCredentialError if any value cannot be resolved.
    """
    values: dict[str, str] = {}
    params: dict[str, str] = {}
    for field in fields:
        env_name, param_env_name = _CREDENTIAL_SOURCES[field]
        if direct := os.environ.get(env_name):
            values[field] = direct
        elif param_name := os.environ.get(param_env_name):
            params[field] = param_name
        else:
            raise MissingCredentialError(
                f"{env_name} or {param_env_name} environment variable not set"
            )

    if params:
        fetched = _read_ssm_parameters(sorted(set(params.values())))
        for field, param_name in params.items():
            value = fetched.get(param_name)
            if not value:
                raise MissingCredentialError(f"SSM parameter is empty: {param_name}")
            values[field] = value

    return values


def load_line_credentials() -> LineCredentials:
    values = _load_credentials("channel_token", "user_id")
    return LineCredentials(values["channel_token"], values["user_id"])


def _read_destination(name: str) -> dict[str, Any]:
    """Read the settings of a destination from ``DESTINATIONS`` (local) or SSM."""
    if local := os.environ.get("DESTINATIONS"):
        settings = json.loads(local).get(name)
        if settings is None:
            raise UnknownDestinationError(f"Unknown destination: {name}")
        return settings

    prefix = os.environ.get("DESTINATION_PARAM_PREFIX")
    if not prefix:
        raise MissingCredentialError("DESTINATION_PARAM_PREFIX environment variable not set")
    param_name = f"{prefix}/{name}"
    try:
        value = _read_ssm_parameters([param_name])[param_name]
    except ParameterNotFoundError as e:
        raise UnknownDestinationError(f"Unknown destination: {name}") from e
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        # 例外には値（送信先の ID など）が入るので、つなげない
        raise InvalidDestinationError(f"Destination {name} is not valid JSON") from None


def resolve_target(destination: str | None) -> LineCredentials | SlackTarget:
    """Resolve a destination name to where and how to send.

    None のときは、宛先の指定がない今までの呼び出しなので、既定の LINE の宛先を返す。
    """
    if destination is None:
        return load_line_credentials()

    # 名前は SSM のパラメータ名の一部になるので、/ などで別のパラメータを読まれないようにする
    if not DESTINATION_PATTERN.fullmatch(destination):
        raise UnknownDestinationError("Unknown destination: invalid name")
    trace.get_current_span().set_attribute("notify.destination", destination)

    match _read_destination(destination):
        case {"service": "line", "to": str(to)} if to:
            return LineCredentials(_load_credentials("channel_token")["channel_token"], to)
        case {"service": "slack", "channel": str(channel)} if channel:
            return SlackTarget(_load_credentials("slack_bot_token")["slack_bot_token"], channel)
        case _:
            raise InvalidDestinationError(f"Destination {destination} has invalid settings")


# 同じリクエストの再送とみなす時間。この時間内に同じリクエストが届いたら、同じ再送キー
# （X-Line-Retry-Key）で LINE に送り、送信済みのバッチは LINE が送らずに 409 を返す。
# この時間を過ぎた再送は新しい再送キーで送るので、別のメッセージとして届く。
RETRY_KEY_TTL_SECONDS = 15 * 60
# Slack に投稿している間、同じメッセージをほかの実行に投稿させない時間。実行が途中で止まっても
# 再送できるよう短くするが、投稿中に切れないよう、Lambda のタイムアウト（30秒）よりは長くする
SLACK_POSTING_TTL_SECONDS = 35

_dynamodb_client: Any = None


class RetryKeyError(Exception):
    pass


def _get_dynamodb_client() -> Any:
    global _dynamodb_client
    if _dynamodb_client is None:
        _dynamodb_client = _create_boto3_client("dynamodb")
    return _dynamodb_client


def _batch_key(user_id: str, messages: list[str], batch_index: int) -> str:
    """Return the key that identifies one batch of one request.

    送り先、リクエストのメッセージ全体、バッチの位置から作る。同じ内容のバッチが
    1つのリクエストに2回あっても、別のバッチとして扱う。リクエスト元は含めない
    （受け取る人は同じなので、別のシステムからの同じリクエストも重複として扱う）。
    """
    payload = json.dumps(
        [user_id, messages, batch_index],
        # ASCII にエスケープしてもしなくても、入力が違えばキーも違うので、どちらでもよい
        ensure_ascii=False,  # pragma: no mutate
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _aws_error_name(error: Exception) -> str:
    # str(error) にはアカウント ID を含む ARN が入ることがあるので、エラーの種類だけを返す
    response = getattr(error, "response", {})
    return response.get("Error", {}).get("Code") or type(error).__name__


def _put_unless_valid(
    table_name: str, key: str, attributes: dict[str, str], ttl_seconds: int
) -> dict[str, str] | None:
    """Store an item unless a valid one exists. すでに有効な項目があれば、書かずにそれを返す。

    DynamoDB の TTL による削除は遅れることがあるので、期限切れは expires_at で判定する。
    """
    now = int(time.time())

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        _get_dynamodb_client().put_item(
            TableName=table_name,
            Item={
                "pk": {"S": key},
                "expires_at": {"N": str(now + ttl_seconds)},
                **{name: {"S": value} for name, value in attributes.items()},
            },
            ConditionExpression="attribute_not_exists(pk) OR expires_at <= :now",
            ExpressionAttributeValues={":now": {"N": str(now)}},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as e:
        code = _aws_error_name(e)
        if code != "ConditionalCheckFailedException":
            # つなげると、トレースに送られるスタックトレースに、アカウント ID を含む ARN が入る
            raise RetryKeyError(f"Failed to write to DynamoDB ({code})") from None
        item = e.response.get("Item", {})
        return {name: value["S"] for name, value in item.items() if "S" in value}
    except BotoCoreError as e:
        raise RetryKeyError(f"Failed to write to DynamoDB ({_aws_error_name(e)})") from e
    return None


@_tracer.start_as_current_span("get_retry_key")
def get_retry_key(table_name: str, batch_key: str) -> str:
    """Return the retry key for the batch, creating one if none is valid.

    すでにあれば（再送や、別の実行環境での同時の処理）、その再送キーを返す。
    """
    retry_key = str(uuid.uuid4())
    existing = _put_unless_valid(
        table_name, batch_key, {"retry_key": retry_key}, RETRY_KEY_TTL_SECONDS
    )
    trace.get_current_span().set_attribute("line.retry_key_reused", existing is not None)
    if existing is None:
        return retry_key
    if not existing.get("retry_key"):
        raise RetryKeyError("Retry key not found in DynamoDB item")
    logger.info("Reusing retry key for a resent batch")
    return existing["retry_key"]


def _finish_slack_message(table_name: str, message_key: str, posted: bool) -> None:
    """Replace the "posting" record with the result of posting.

    失敗したときは期限切れにして、すぐに再送できるようにする。
    """
    from botocore.exceptions import BotoCoreError, ClientError

    # 期限切れを 0 で表すと、DynamoDB の TTL は5年より前の期限の項目を消さないので、残り続ける
    expires_at = int(time.time()) + (RETRY_KEY_TTL_SECONDS if posted else 0)
    try:
        _get_dynamodb_client().put_item(
            TableName=table_name,
            Item={
                "pk": {"S": message_key},
                "expires_at": {"N": str(expires_at)},
                "status": {"S": "posted" if posted else "failed"},
            },
        )
    except (ClientError, BotoCoreError) as e:
        # 投稿は済んでいることがある。失敗として返すと再送されて二重に届くので、エラーにしない
        logger.error("Failed to record the result of a Slack message (%s)", _aws_error_name(e))


def deliver_slack_messages(
    raw_messages: list[str], bot_token: str, channel: str, dry_run: bool = False
) -> LambdaResponse:
    """Post each message to a Slack channel.

    Slack には LINE の再送キーにあたる公開の仕組みがない。投稿の前に「投稿済み」と記録すると、
    結果が分からないまま失敗したメッセージが再送でも届かないので、投稿の前は短い期限の
    「投稿中」だけを記録し、成功したあとに「投稿済み」に書き換える。
    """
    if dry_run:
        trace.get_current_span().set_attribute("notify.dry_run", True)
    messages = validate_messages(raw_messages)
    if not messages:
        logger.warning("No valid messages after validation")
        return {"statusCode": 400, "body": json.dumps({"error": "No valid messages to send"})}

    texts = [escape_slack_text(message) for message in messages]
    if any(len(text) > SLACK_MAX_TEXT_LENGTH for text in texts):
        error = (
            f"Message is too long for Slack (max {SLACK_MAX_TEXT_LENGTH} characters "
            "after escaping &, < and >)"
        )
        logger.warning("%s", error)
        return {"statusCode": 400, "body": json.dumps({"error": error})}

    if dry_run:
        result = validate_slack_token(bot_token)
        if result["statusCode"] != 200:
            return result
        return {
            "statusCode": 200,
            "body": json.dumps({"message": f"Dry run: would send {len(messages)} message(s)"}),
        }

    table_name = os.environ.get("RETRY_KEY_TABLE_NAME")
    for i, text in enumerate(texts, start=1):
        message_key = _batch_key(f"slack:{channel}", messages, i)
        if table_name:
            try:
                existing = _put_unless_valid(
                    table_name, message_key, {"status": "posting"}, SLACK_POSTING_TTL_SECONDS
                )
            except RetryKeyError as e:
                logger.error("Message %d: %s", i, e)
                return {"statusCode": 500, "body": json.dumps({"error": str(e)})}
            if existing and existing.get("status") == "posted":
                logger.info("Message %d/%d was already posted, skipping", i, len(texts))
                continue
            if existing:
                error = "The same message is being posted by another request"
                logger.warning("Message %d/%d: %s", i, len(texts), error)
                return {"statusCode": 503, "body": json.dumps({"error": error})}
        result = post_slack_message(text, bot_token, channel)
        if table_name:
            _finish_slack_message(table_name, message_key, posted=result["statusCode"] == 200)
        if result["statusCode"] != 200:
            logger.error("Message %d/%d failed: %s", i, len(texts), result)
            return result

    return {
        "statusCode": 200,
        "body": json.dumps({"message": f"Successfully sent {len(messages)} message(s)"}),
    }


def deliver(
    target: LineCredentials | SlackTarget, messages: list[str], dry_run: bool
) -> LambdaResponse:
    if isinstance(target, SlackTarget):
        return deliver_slack_messages(messages, target.bot_token, target.channel, dry_run=dry_run)
    return deliver_messages(messages, target.channel_token, target.user_id, dry_run=dry_run)


def deliver_messages(
    raw_messages: list[str], channel_token: str, user_id: str, dry_run: bool = False
) -> LambdaResponse:
    """Validate, format, batch and push messages to LINE.

    dry_run が True のときは、LINE の validate API でバッチごとにメッセージを確認し、送信はしない。
    """
    if dry_run:
        # dry run のときだけ付ける。dry run のトレースは notify.dry_run=true で検索でき、
        # 通常の送信のトレースには属性が付かない
        trace.get_current_span().set_attribute("notify.dry_run", True)
    messages = validate_messages(raw_messages)
    if not messages:
        logger.warning("No valid messages after validation")
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "No valid messages to send"}),
        }

    formatted = format_line_messages(messages)
    batches = split_into_batches(formatted)
    trace.get_current_span().set_attribute("line.batch_count", len(batches))

    if dry_run:
        for i, batch in enumerate(batches, start=1):
            logger.debug("Validating batch %d/%d", i, len(batches))
            result = validate_push_messages(batch, channel_token)
            if result["statusCode"] != 200:
                logger.error("Dry run: batch %d failed validation: %s", i, result)
                return result

        logger.info(
            "Dry run: would send %d message(s) in %d batch(es)", len(messages), len(batches)
        )
        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "message": f"Dry run: would send {len(messages)} message(s) "
                    f"in {len(batches)} batch(es)"
                }
            ),
        }

    # dry run の分は含めず、実際に送信したリクエストのバッチ数だけを記録する
    _batch_count_histogram.record(len(batches))
    logger.info("Sending %d message(s) in %d batch(es)", len(messages), len(batches))

    # 未設定のとき（ローカルで DynamoDB を使わないときなど）は再送キーを付けない
    table_name = os.environ.get("RETRY_KEY_TABLE_NAME")
    for i, batch in enumerate(batches, start=1):
        retry_key = None
        if table_name:
            try:
                retry_key = get_retry_key(table_name, _batch_key(user_id, messages, i))
            except RetryKeyError as e:
                logger.error("Batch %d: %s", i, e)
                return {"statusCode": 500, "body": json.dumps({"error": str(e)})}
        logger.debug("Sending batch %d/%d", i, len(batches))
        result = push_messages(batch, channel_token, user_id, retry_key=retry_key)
        if result["statusCode"] == 409 and retry_key:
            logger.info("Batch %d/%d was already sent, skipping", i, len(batches))
            continue
        if result["statusCode"] != 200:
            logger.error("Batch %d failed: %s", i, result)
            return result

    # 再送でも、最初のリクエストと同じレスポンスを返す
    logger.info("All messages sent successfully")
    return {
        "statusCode": 200,
        "body": json.dumps({"message": f"Successfully sent {len(messages)} message(s)"}),
    }


@_tracer.start_as_current_span("handle_notify")
def handle_notify(event: LambdaEvent, destination: str | None = None) -> LambdaResponse:
    try:
        target = resolve_target(destination)
    except UnknownDestinationError as e:
        logger.warning("%s", e)
        return {"statusCode": 404, "body": json.dumps({"error": str(e)})}
    except (MissingCredentialError, InvalidDestinationError) as e:
        logger.error("%s", e)
        return {"statusCode": 500, "body": json.dumps({"error": str(e)})}

    try:
        request = parse_request(event)
    except ValueError as e:
        logger.warning("Failed to parse request: %s", e)
        return {
            "statusCode": 400,
            "body": json.dumps({"error": str(e)}),
        }

    return deliver(target, request.messages, request.dry_run)


@_tracer.start_as_current_span("handle_scheduled")
def handle_scheduled(event: ScheduledEvent) -> LambdaResponse:
    """Handle a direct invocation from EventBridge Scheduler.

    Raises ScheduledNotificationError on failure so that the asynchronous
    invocation is recorded as an error (and retried by Lambda).
    """
    schedule_arn = event.get("schedule_arn")
    if schedule_arn:
        trace.get_current_span().set_attribute("scheduler.schedule_arn", schedule_arn)
    logger.info("Scheduled invocation (schedule_arn=%s)", schedule_arn)

    destination = event.get("destination")
    if destination is not None and not isinstance(destination, str):
        raise ScheduledNotificationError("'destination' of a scheduled event must be a str")

    try:
        target = resolve_target(destination)
    except (MissingCredentialError, UnknownDestinationError, InvalidDestinationError) as e:
        logger.error("%s", e)
        raise ScheduledNotificationError(str(e)) from e

    raw_messages = event.get("messages")
    if not is_str_list(raw_messages):
        raise ScheduledNotificationError("Scheduled event must have 'messages' as a list of str")

    result = deliver(target, raw_messages, is_dry_run(event))
    if result["statusCode"] != 200:
        raise ScheduledNotificationError(result["body"])
    return result


def is_scheduled_event(event: LambdaEvent | ScheduledEvent) -> TypeIs[ScheduledEvent]:
    return event.get("source") == SCHEDULER_EVENT_SOURCE


def flush_logs() -> None:
    """Flush OTel logs before Lambda freezes the execution environment.

    The Lambda instrumentation flushes only traces and metrics, so logs batched by the SDK
    would wait until the next invocation (or be lost when the environment shuts down).
    """
    provider = get_logger_provider()
    # opentelemetry-instrument を通さない（SDK が設定されていない）ときは、API の
    # ProxyLoggerProvider が返るので flush しない
    if isinstance(provider, LoggerProvider):
        provider.force_flush(timeout_millis=LOG_FLUSH_TIMEOUT_MILLIS)


def lambda_handler(event: LambdaEvent | ScheduledEvent, context: Any) -> LambdaResponse:
    try:
        return route(event)
    finally:
        flush_logs()


def route(event: LambdaEvent | ScheduledEvent) -> LambdaResponse:
    logger.info("Lambda invoked")

    if is_scheduled_event(event):
        return handle_scheduled(event)

    if event.get("httpMethod") == "GET" and event.get("path") == "/docs":
        return serve_docs()

    if event.get("httpMethod") == "POST" and event.get("path") == "/webhook":
        return handle_webhook(event)

    # 名前が空の /notify/ も宛先ありとして扱い（404）、既定の宛先に誤って送らないようにする
    path = event.get("path") or ""
    if path.startswith("/notify/"):
        return handle_notify(event, path.removeprefix("/notify/"))

    return handle_notify(event)
