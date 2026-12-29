import re
from pathlib import Path

SRC = Path(__file__).parents[2] / "src"


def _config(package: str) -> str:
    """Return collector.yaml without comment lines."""
    lines = (SRC / package / "collector.yaml").read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_both_lambdas_use_same_config():
    assert _config("nandemo_oshirase") == _config("nandemo_oshirase_quota")


def test_account_id_is_redacted_with_same_pattern_everywhere():
    # 一部だけ直すと、残りの場所からアカウント ID が送られ続けても気づけない
    config = _config("nandemo_oshirase")
    statements = re.findall(r"- replace_(?:all_)?patterns?\(.*", config)
    patterns = re.findall(r'("\(arn:.*?", ".*?")\)', config)

    assert len(patterns) == len(statements) > 0
    assert len(set(patterns)) == 1
