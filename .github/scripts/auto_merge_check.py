"""PR を自動でマージしてよいかを判定し、結果を PR のコメントに載せる。マージはしない。

引数がなければ、開いている develop 向けの PR をすべて判定する。
コメントせずに、指定した PR の結果だけを見るには、--dry-run と PR の番号を付ける。
"""

# scripts/ に置かないのは、scripts/ だけの変更は「自動でよい」と判定されるため。
# 判定の条件を変える PR は、必ず人が見るようにする

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any

BASE_BRANCH = "develop"
ALLOWED_PREFIXES = ("src/", "scripts/", "tests/", "docs/")
ALLOWED_FILES = ("README.md", "openapi.yaml")

MARKER = "<!-- auto-merge-check -->"
BOT = "github-actions[bot]"
MAX_LISTED_FILES = 5
MINIMIZE = """
mutation($id: ID!) {
  minimizeComment(input: { subjectId: $id, classifier: OUTDATED }) {
    minimizedComment { isMinimized }
  }
}
"""


@dataclass(frozen=True)
class Condition:
    ok: bool
    text: str


def judge(
    head_sha: str,
    files: list[str],
    check_runs: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
) -> list[Condition]:
    return [_judge_files(files), _judge_ci(check_runs), _judge_review(head_sha, reviews)]


def render(head_sha: str, conditions: list[Condition]) -> str:
    verdict = "🟢 自動でよい" if all(c.ok for c in conditions) else "👀 人が見る"
    lines = [f"- {'✅' if c.ok else '❌'} {c.text}" for c in conditions]
    return "\n".join(
        [
            MARKER,
            f"## 自動マージの判定：{verdict}",
            "",
            *lines,
            "",
            f"対象のコミット: {head_sha}",
            "",
            "判定を表示するだけで、マージはされません。",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("numbers", nargs="*", type=int)
    args = parser.parse_args()

    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    if args.numbers:
        pulls = [_gh(f"{repo}/pulls/{n}") for n in args.numbers]
    else:
        pulls = _gh_list(f"{repo}/pulls?state=open&base={BASE_BRANCH}")

    for pull in pulls:
        # Dependabot の PR は、CI の auto-merge ジョブが別の条件で判定する
        if pull["user"]["type"] == "Bot":
            continue
        number, head_sha = pull["number"], pull["head"]["sha"]
        files = _gh_list(f"{repo}/pulls/{number}/files")
        checks = _gh(f"{repo}/commits/{head_sha}/check-runs?check_name=CI%20result")
        reviews = _gh_list(f"{repo}/pulls/{number}/reviews")
        # 名前を変えたファイルは、変更前の名前も判定に入れる（tf から docs へ移した場合など）
        names = [
            name for f in files for name in (f["filename"], f.get("previous_filename")) if name
        ]
        check_runs = checks["check_runs"]
        body = render(head_sha, judge(head_sha, names, check_runs, reviews))
        print(f"#{number}\n{body}\n")
        # CI が終わる前の判定は必ず「人が見る」になり、CI が終わると判定し直すので、コメントしない
        if not args.dry_run and _ci_finished(check_runs):
            _post_comment(repo, number, body)


def _judge_files(files: list[str]) -> Condition:
    outside = [f for f in files if not f.startswith(ALLOWED_PREFIXES) and f not in ALLOWED_FILES]
    if not files:
        return Condition(False, "変更したファイルがない")
    if not outside:
        return Condition(True, "変更したファイルは、すべて自動でよい範囲にある")
    listed = "、".join(f"`{f}`" for f in outside[:MAX_LISTED_FILES])
    rest = len(outside) - MAX_LISTED_FILES
    suffix = f" ほか{rest}件" if rest > 0 else ""
    return Condition(False, f"人が見るファイルを変えている：{listed}{suffix}")


def _ci_finished(check_runs: list[dict[str, Any]]) -> bool:
    return bool(check_runs) and all(c["status"] == "completed" for c in check_runs)


def _judge_ci(check_runs: list[dict[str, Any]]) -> Condition:
    if any(c["status"] != "completed" for c in check_runs):
        return Condition(False, "CI がまだ終わっていない")
    if not check_runs:
        return Condition(False, "CI の結果がまだない")
    if all(c["conclusion"] == "success" for c in check_runs):
        return Condition(True, "CI が成功している")
    return Condition(False, "CI が成功していない")


def _judge_review(head_sha: str, reviews: list[dict[str, Any]]) -> Condition:
    claude = [
        r
        for r in reviews
        if r["user"] and r["user"]["login"] == BOT and r["body"].startswith("## Claude Review")
    ]
    if not claude:
        return Condition(False, "Claude のレビューがまだない")
    latest = max(claude, key=lambda r: r["submitted_at"])
    if latest["commit_id"] != head_sha:
        return Condition(
            False,
            "Claude のレビューが、最新のコミットを見ていない"
            "（`@claude review` とコメントすると、もう一度レビューされる）",
        )
    if "指摘はありません" not in latest["body"]:
        return Condition(False, "Claude のレビューに指摘がある")
    if "確認できなかったこと" in latest["body"]:
        return Condition(False, "Claude のレビューに「確認できなかったこと」がある")
    return Condition(True, "Claude のレビューが最新のコミットを見ていて、指摘がない")


def _post_comment(repo: str, number: int, body: str) -> None:
    comments = _gh_list(f"{repo}/issues/{number}/comments")
    mine = [c for c in comments if c["user"]["login"] == BOT and c["body"].startswith(MARKER)]
    if mine and mine[-1]["body"] == body:
        return
    # 前のコメントを書き換えないのは、位置が変わらず、やり取りが長い PR で GitHub に隠されるため
    _gh(f"{repo}/issues/{number}/comments", "-f", f"body={body}")
    for comment in mine:
        _gh("graphql", "-f", f"query={MINIMIZE}", "-f", f"id={comment['node_id']}")


def _gh(path: str, *args: str) -> Any:
    result = subprocess.run(["gh", "api", path, *args], check=True, stdout=subprocess.PIPE)
    return json.loads(result.stdout)


def _gh_list(path: str) -> list[dict[str, Any]]:
    # --paginate は使わない。ページごとの配列をつなげて返すかが、gh のバージョンで違うため
    items: list[dict[str, Any]] = []
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        batch = _gh(f"{path}{separator}per_page=100&page={page}")
        items += batch
        if len(batch) < 100:
            return items
        page += 1


if __name__ == "__main__":
    main()
