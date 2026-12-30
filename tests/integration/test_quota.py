"""Integration tests for the LINE message quota Lambda (nandemo-oshirase-quota).

Requires the local stack from `podman-compose up -d` to be running:
stub (Mockoon), otel-collector, jaeger, prometheus and lambda-quota.
The stub returns {"type": "limited", "value": 200} and {"totalUsage": 42}.
"""

import time

from stack import (
    JAEGER_URL,
    QUOTA_LAMBDA_URL,
    get_json,
    invoke,
    prometheus_value,
    wait_for,
    wait_for_next_scrape,
)


def _invoke_quota_lambda() -> dict:
    # EventBridge Scheduler からの呼び出しと同じく、イベントの中身は使わない
    return invoke({}, QUOTA_LAMBDA_URL)


def test_returns_usage_and_limit():
    assert _invoke_quota_lambda() == {"totalUsage": 42, "limit": 200}


def test_usage_and_limit_recorded_in_prometheus():
    start = time.time()
    _invoke_quota_lambda()
    wait_for_next_scrape()
    # unit が {message} なので、Prometheus の名前に単位の接尾辞（_ratio など）は付かない
    for name, value in (("line_quota_consumption", 42), ("line_quota_limit", 200)):
        assert prometheus_value(name) == value
        # 値はいつも同じなので、前の実行の値で成功しないよう、記録した時刻も確かめる
        assert (prometheus_value(f"timestamp({name})") or 0) >= start


def test_line_api_calls_recorded_in_jaeger():
    # 前の実行のトレースを見ないよう、この呼び出しより後に始まったものだけを探す
    start = int(time.time() * 1_000_000)
    _invoke_quota_lambda()

    def fetch() -> list[dict]:
        url = f"{JAEGER_URL}/api/traces?service=nandemo-oshirase-quota&limit=1"
        return get_json(f"{url}&start={start}&end={int(time.time() * 1_000_000)}")["data"]

    span_names = {span["operationName"] for trace in wait_for(fetch) for span in trace["spans"]}
    assert {"get_message_quota", "get_message_consumption"} <= span_names
