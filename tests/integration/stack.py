"""`podman-compose up -d` で起動したスタックを、結合テストから使うための関数。"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

LAMBDA_URL = "http://localhost:9000/2015-03-31/functions/function/invocations"
QUOTA_LAMBDA_URL = "http://localhost:9001/2015-03-31/functions/function/invocations"
JAEGER_URL = "http://localhost:16686"
PROMETHEUS_URL = "http://localhost:9090"
LOKI_URL = "http://localhost:3100"
STUB_LOGS_URL = "http://localhost:3001/mockoon-admin/logs?limit=100"

# テレメトリが届くのを待つときの、問い合わせの間隔（秒）
POLL_INTERVAL = 0.1


def get_json(url: str, headers: dict[str, str] | None = None) -> Any:
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=headers or {}), timeout=5
    ) as res:
        return json.loads(res.read())


def wait_for[T](fetch: Callable[[], T], timeout: float = 15) -> T:
    """fetch の結果が真になるまで繰り返し、最後の結果を返す（時間切れのときは偽のまま返す）。"""
    deadline = time.monotonic() + timeout
    while not (result := fetch()) and time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL)
    return result


def invoke(event: dict, url: str = LAMBDA_URL) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(event).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.loads(res.read())


def notify(body: dict, path: str = "/notify", trace_id: str | None = None) -> dict:
    """通知の API を呼ぶ。trace_id を渡すと、呼び出し元のトレースとして traceparent に付ける。"""
    headers = {"x-api-key": "test"}
    if trace_id:
        headers["traceparent"] = f"00-{trace_id}-00f067aa0ba902b7-01"
    return invoke(
        {"httpMethod": "POST", "path": path, "headers": headers, "body": json.dumps(body)}
    )


def wait_for_spans(trace_id: str) -> dict[str, list[dict]]:
    """トレースが Jaeger に届くのを待ち、span の名前ごとに、それぞれの span のタグを返す。"""

    def fetch() -> list[dict]:
        try:
            return get_json(f"{JAEGER_URL}/api/traces/{trace_id}")["data"]
        except urllib.error.HTTPError:
            return []  # まだ Jaeger に届いていない

    spans: dict[str, list[dict]] = {}
    for trace in wait_for(fetch):
        for span in trace["spans"]:
            tags = {tag["key"]: tag["value"] for tag in span["tags"]}
            spans.setdefault(span["operationName"], []).append(tags)
    return spans


def prometheus_value(query: str) -> float | None:
    url = f"{PROMETHEUS_URL}/api/v1/query?query={urllib.parse.quote(query)}"
    result = get_json(url)["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def wait_for_next_scrape() -> None:
    """今より後に始まる Prometheus の取得を待つ。これより前に Lambda が送った値は、すべて読める。"""
    now = time.time()
    query = 'timestamp(up{job="otel-collector"})'
    assert wait_for(lambda: (prometheus_value(query) or 0) > now), "Prometheus is not scraping"
