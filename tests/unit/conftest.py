import functools
from typing import Any

import boto3
from hypothesis import HealthCheck, settings

# mutmut は同じプロセスで pytest を何度も実行するので、differing_executors に引っかかる。
# mutmut からは --hypothesis-profile=mutmut を渡してこのプロファイルを使う（pyproject.toml 参照）
settings.register_profile(
    "mutmut",
    suppress_health_check=[HealthCheck.differing_executors],
    deadline=None,
    database=None,
)


@functools.cache
def aws_client(service: str) -> Any:
    """ダミーの認証情報の boto3 クライアントを返す。

    クライアントを作るたびに API の定義を読むと遅いので、テスト全体で使い回す。
    応答は、テストごとに moto の mock_aws か botocore の Stubber で決める。
    """
    return boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name="ap-northeast-1",
    ).client(service)
