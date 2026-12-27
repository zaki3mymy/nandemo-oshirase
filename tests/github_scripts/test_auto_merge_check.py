import pytest
from auto_merge_check import judge, render

HEAD = "a" * 40
CI_OK = [{"status": "completed", "conclusion": "success"}]


def review(body="指摘はありません", commit=HEAD, login="github-actions[bot]", at="2026-01-01"):
    return {
        "user": {"login": login},
        "body": f"## Claude Review\n\n{body}",
        "commit_id": commit,
        "submitted_at": at,
    }


def verdict(files=("src/a.py",), checks=CI_OK, reviews=None):
    conditions = judge(HEAD, list(files), checks, [review()] if reviews is None else reviews)
    return render(HEAD, conditions).splitlines()[1].split("：")[1]


AUTO = "🟢 自動でよい"
HUMAN = "👀 人が見る"


def test_auto_when_every_condition_is_met():
    files = ["src/a.py", "scripts/b.sh", "tests/c.py", "docs/d.md", "README.md", "openapi.yaml"]
    assert verdict(files) == AUTO


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/scripts/auto_merge_check.py",
        "tf/modules/main.tf",
        "REVIEW.md",
        "uv.lock",
        "pyproject.toml",
        "docs.md",
    ],
)
def test_human_when_a_file_outside_the_range_is_changed(path):
    assert verdict(["src/a.py", path]) == HUMAN


def test_human_when_no_file_is_changed():
    assert verdict([]) == HUMAN


@pytest.mark.parametrize(
    "checks",
    [
        [],
        [{"status": "in_progress", "conclusion": None}],
        [{"status": "completed", "conclusion": "failure"}],
        [{"status": "completed", "conclusion": "skipped"}],
    ],
)
def test_human_when_ci_has_not_succeeded(checks):
    assert verdict(checks=checks) == HUMAN


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review(commit="b" * 40)],
        [review(login="someone")],
        [review("🔴 重要 0件、🟡 軽微 1件、🟣 既存 0件")],
        [review("指摘はありません\n\n確認できなかったこと\n- uv のバージョン")],
        [review(at="2026-01-01"), review("🔴 重要 1件", at="2026-01-02")],
    ],
    ids=["none", "old commit", "not the bot", "findings", "unverified", "newer has findings"],
)
def test_human_when_the_claude_review_is_not_clean(reviews):
    assert verdict(reviews=reviews) == HUMAN


def test_only_the_latest_claude_review_counts():
    old = review("🔴 重要 1件", at="2026-01-01")
    assert verdict(reviews=[review(at="2026-01-02"), old]) == AUTO


def test_comment_shows_the_failed_condition_and_the_commit():
    body = render(HEAD, judge(HEAD, ["tf/a.tf", "src/a.py"], CI_OK, [review()]))
    assert "- ❌ 人が見るファイルを変えている：`tf/a.tf`" in body
    assert f"対象のコミット: {HEAD}" in body
