"""Integration tests verifying OTel telemetry reaches Jaeger, Prometheus and Loki.

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), otel-collector, jaeger, prometheus, loki and lambda.
"""

import secrets
import urllib.parse
import uuid

import pytest
from stack import (
    LOKI_URL,
    get_json,
    notify,
    prometheus_value,
    wait_for,
    wait_for_next_scrape,
    wait_for_spans,
)


def _sent_count(status: str) -> float:
    wait_for_next_scrape()
    return prometheus_value(f'sum(line_notifications_sent_total{{status="{status}"}})') or 0


def test_trace_linked_from_external_caller():
    # 外部アプリからの呼び出しをシミュレート: traceparent をイベントの headers に注入する
    trace_id = secrets.token_hex(16)

    response = notify({"message": f"分散トレーシング結合テスト {uuid.uuid4()}"}, trace_id=trace_id)

    assert response["statusCode"] == 200
    assert "push_messages" in wait_for_spans(trace_id), "trace_id が Jaeger に記録されていない"


@pytest.mark.parametrize(
    ("message", "status"), [("結合テスト用メッセージ", "success"), ("__error__", "error")]
)
def test_metrics_recorded_in_prometheus(message, status):
    # ほかのテストが送った分で成功しないよう、送る前後で件数が変わることを確かめる。
    # ローカルの collector は、間にこの件数のない送信（ほかの通知や定期的な送信）が入ると
    # 1 から数え直す。数え直しても値が変わるように、先に 2 回送って 2 以上にしておく
    for _ in range(2):
        notify({"message": f"{message} {uuid.uuid4()}"})
    before = _sent_count(status)

    notify({"message": f"{message} {uuid.uuid4()}"})

    assert _sent_count(status) != before


def test_logs_recorded_in_loki_with_trace_id():
    # 呼び出し元の trace_id を渡し、その実行のログに同じ trace_id が付いて Loki に届くことを確かめる
    trace_id = secrets.token_hex(16)

    response = notify({"message": f"ログの結合テスト {uuid.uuid4()}"}, trace_id=trace_id)

    assert response["statusCode"] == 200
    # Loki は OTLP の service.name を service_name ラベルに、trace_id を structured metadata にする
    query = f'{{service_name="nandemo-oshirase"}} | trace_id="{trace_id}"'
    url = f"{LOKI_URL}/loki/api/v1/query_range?query={urllib.parse.quote(query)}&since=5m"
    streams = wait_for(lambda: get_json(url)["data"]["result"], timeout=30)
    lines = [line for stream in streams for _, line in stream["values"]]
    assert "Lambda invoked" in lines, f"trace_id={trace_id} のログが Loki に無い: {lines}"
