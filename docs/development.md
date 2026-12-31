# 開発

PR のタイトルの付け方とリリースの流れは [release.md](release.md) を見てください。

## 開発環境

開発に使うツールは [flake.nix](../flake.nix) で管理する。

| ツール | 用途 |
| --- | --- |
| uv | Python と依存関係の管理 |
| gnumake | 開発で使うコマンド（[Makefile](../Makefile) のターゲット） |
| pre-commit | コミット前のチェック。開発環境に入ると、フックが自動で入る（flake.nix の `shellHook`） |
| nodejs | `scripts/build-docs.sh` の `npx`（API のドキュメントのビルド） |

次のものは flake に入れていないので、別に入れる。

- Python：uv が `.python-version` を見て入れる（CI の `setup-uv` と同じ）。ruff などの Python のツールは uv.lock で管理し、`uv run` で使う
- terraform：unfree で cache.nixos.org にビルド済みのものがなく、flake.lock を更新するたびにソースからのビルド（数分）がかかるため。CI では `hashicorp/setup-terraform` で入れる
- podman・podman-compose：コンテナでの動作確認に使う。コンテナのランタイムなので OS 側で用意する

[direnv](https://direnv.net/) を使うと、このディレクトリに入ったときに自動でツールが PATH に入る（[.envrc](../.envrc)）。direnv を使わないときは `nix develop` を実行する。

```shell
direnv allow   # または nix develop
```

- ツールのバージョンは、flake.lock の nixpkgs のコミット（`rev`）で決まる。nixpkgs のコミットを進めると、すべてのツールがまとめて新しくなる。
  - 更新は Dependabot が週に1回 PR を作る。手で上げるときは `nix flake update` を実行する。
  - 実際のバージョンは `nix develop -c uv --version` や `nix eval --inputs-from . --raw nixpkgs#uv.version` で確かめられる。
- uv のバージョンは `pyproject.toml` の `[tool.uv] required-version` の範囲のものを使う（CI も同じ範囲の uv を使う）。nixpkgs を進めて uv が範囲から外れたら、`required-version` と CI の uv を合わせて上げる。

## セットアップ

```bash
# 依存関係のインストール
uv sync --dev

# テスト実行
make test
```

テストや lint などのコマンドは、[Makefile](../Makefile) のターゲットにまとめています。`make` だけを実行すると、一覧が出ます。

pre-commit のフックは、開発環境に入ったとき（`direnv allow` のあと、または `nix develop`）に自動で入ります。フックも make のターゲットを呼びます。すべてのファイルを検査するときは `make pre-commit` を実行します。

## ローカル環境変数の設定

ローカル実行に必要な秘匿情報は `.env.local` で管理します（git 管理対象外）。

```bash
cp .env.example .env.local
# .env.local を編集して値を設定
```

## コンテナでの動作確認

`podman-compose` を使い、lambdaコンテナ（AWS Lambda Runtime Interface Emulator）と、LINE APIのスタブ（`mockoon/cli`）、OTelのテレメトリ収集・可視化スタック（otel-collector / Jaeger / Prometheus / Loki / Grafana）を起動して疎通確認できます。lambdaコンテナは `LINE_API_BASE_URL=http://stub:3000` を参照し、本番のLINE APIではなくstubにリクエストを送ります。

[再送](architecture.md#再送冪等性)の再送キーは DynamoDB Local（`dynamodb`、`http://localhost:8000`）に保存します。テーブルは `dynamodb-init` が起動時に作ります（データはメモリにだけあり、止めると消えます）。宛先は `podman-compose.yml` の環境変数 `DESTINATIONS` で決めていて、`/notify/test-line` と `/notify/test-slack` を使えます。Slack API も同じ stub が受けます（ボディに `__error__` が含まれると、`200` で `{"ok": false}` を返します）。stub が受け取ったリクエストは `curl -H "Authorization: Bearer local" "http://localhost:3001/mockoon-admin/logs?limit=100"` で見られます。stub の push API は、ボディに `__error__` が含まれると `500` を、`__already_sent__` が含まれると `409`（送信済みの再送キー）を返します。

```bash
podman-compose up --build
```

起動後、Lambda RIE のエンドポイント（`http://localhost:9000/2015-03-31/functions/function/invocations`）経由で各エンドポイントを呼び出せます。

```bash
# POST /notify
curl -X POST "http://localhost:9000/2015-03-31/functions/function/invocations" \
  -d '{"httpMethod":"POST","path":"/notify","body":"{\"message\":\"Hello!\"}"}'

# POST /notify/{宛先名}
curl -X POST "http://localhost:9000/2015-03-31/functions/function/invocations" \
  -d '{"httpMethod":"POST","path":"/notify/test-slack","body":"{\"message\":\"Hello!\"}"}'

# POST /webhook
curl -X POST "http://localhost:9000/2015-03-31/functions/function/invocations" \
  -d '{"httpMethod":"POST","path":"/webhook","body":"{\"events\":[]}"}'

# GET /docs
curl -X POST "http://localhost:9000/2015-03-31/functions/function/invocations" \
  -d '{"httpMethod":"GET","path":"/docs"}'
```

### LINE の利用数を取得する Lambda（lambda-quota）

LINE の当月の利用数と上限を取得する Lambda（`src/nandemo_oshirase_quota`）は、`lambda-quota` コンテナ（`http://localhost:9001`）で動きます。送信の Lambda と同じイメージで、ハンドラーだけを変えています。stub は上限に `{"type": "limited", "value": 200}`、利用数に `{"totalUsage": 42}` を返します。

```bash
curl -X POST "http://localhost:9001/2015-03-31/functions/function/invocations" -d '{}'
# => {"totalUsage": 42, "limit": 200}
```

メトリクス `line_quota_consumption`・`line_quota_limit` が Prometheus に、`get_message_quota`・`get_message_consumption` の span が Jaeger（サービス `nandemo-oshirase-quota`）に届きます。

## OTelメトリクス・トレース・ログの確認

lambdaコンテナは `AWS_LAMBDA_EXEC_WRAPPER` により `opentelemetry-instrument` 経由で起動され、OTLP/HTTPでotel-collectorにテレメトリを送信します。上記のリクエストを送った後、以下のUIで確認できます。

| ツール | URL | 用途 |
|--------|-----|------|
| Jaeger | http://localhost:16686 | トレースの可視化 |
| Grafana | http://localhost:3000 | メトリクスダッシュボード、ログ（Prometheus・Jaeger・Lokiのデータソースは自動プロビジョニング済み、初回ログインは `admin` / `admin`） |
| Prometheus | http://localhost:9090 | メトリクスの生データ確認 |
| Loki | http://localhost:3100 | ログの保存先（Grafana の Explore でデータソース Loki を選び、`{service_name="nandemo-oshirase"}` で確認。ログの `trace_id` から Jaeger のトレースを開ける） |

ローカル用のCollector/Prometheus設定は `config/` ディレクトリにまとめています（`config/otel-collector-config.yaml`、`config/prometheus.yml`、`config/grafana/`）。

## 結合テスト

`tests/integration/` には、手動計装したトレース・メトリクスと、ログが実際にJaeger・Prometheus・Lokiまで届いていることを確認する結合テストがあります。`make test` の対象には含まれず、`podman-compose up -d` でスタック一式を起動した状態で明示的に実行します。

```bash
podman-compose up -d
uv run pytest tests/integration/
```

- スタックを呼び出す処理と、テレメトリが届くのを待つ処理は `tests/integration/stack.py` にまとめています。
- テレメトリのテストは、ほかのテストや前の実行が送ったデータで成功しないように書きます。トレースとログは、呼び出しごとに新しい `trace_id` を渡して探します。値がいつも同じメトリクスは、記録した時刻も確かめます。
- `test_cli.py` はスタックがなくても動きます（moto を使います）。

## 仕様の検証

二重配信防止の仕様（`specs/*.qnt`）は、[Quint](https://quint-lang.org/) で書いています。Quint と、検証に使う Java は、`flake.nix` の専用の devShell（`quint`）に入れています。どちらのコマンドもその中で動くので、普段の開発環境から実行できます。初回は約 1.3GB をダウンロードします。

| コマンド | 内容 |
| --- | --- |
| `make quint` | 型、具体的な流れ（`run ...Test`）、ランダムに選んだ状態遷移を調べる。仕様を変えたコミットでは pre-commit でも動く |
| `make quint-verify` | リクエスト3件などの小さな大きさで、起こりうるすべての状態を調べる。2分ほどかかる |

CI では、仕様のファイル、Makefile、flake.nix、flake.lock のどれかが変わった PR でだけ両方を動かします。違反が見つかると、そこに至るまでの状態の列が表示されます。

## ミューテーションテスト

[mutmut](https://github.com/boxed/mutmut) で単体テストの検証の強さを確認できます。ソースを少し書き換えたもの（ミュータント）ごとに `tests/unit/` を流し、テストが落ちなかったもの（survived）が「実行はしているが結果を検証できていない」箇所です。設定は `pyproject.toml` の `[tool.mutmut]` にあります。

```bash
make mutation-test             # 実行（作業用に mutants/ が作られる）
uv run mutmut results          # survived の一覧
uv run mutmut show <名前>       # ミュータントの差分を表示
uv run mutmut browse           # TUI で確認
```

mutmut は同じプロセスで pytest を何度も実行するため、hypothesis のプロファイル `mutmut`（`tests/unit/conftest.py`）を使い、カバレッジ計測も切っています。ログの文言はテストで固定しないので、`logger.` を含む行はミュータントを作りません。

mutmut は、デコレータの付いた関数（`@_tracer.start_as_current_span(...)` を付けた `handle_notify`・`push_messages` など）と `@property` のミュータントを作りません。週次の issue にも出ないので、これらの関数を変えたときは、テストが結果を確かめているかを別に見てください。

### 週次の issue

`.github/workflows/mutation-test.yml` が毎週月曜 7:53（日本時間）に mutmut を実行し、`scripts/mutation_report.py` で survived を次のように分類します。分類は差分のトークンを比べるだけの決定論的なルールです。

| 区分 | 内容 |
|---|---|
| 高 | 演算子・条件・制御（`and`/`or`、`+`/`-`、比較、`break`/`continue`）、数値・真偽値の変更 |
| 中 | 値の `None` への置き換え、引数・キーワードの削除 |
| 低 | 文字列リテラルだけの変更（例外メッセージ・dict のキー・既定値など） |
| 対象外 | `help`・`metavar`・span 名など、振る舞いに関わらない文字列の変更 |

- 高・中が 1 件以上あれば、開いている issue の本文を最新の結果で上書きします（無ければ作ります）。
- 高・中が 0 件になったら、その issue にコメントしてクローズします。その後また見つかったら、新しい issue を作ります。
- PR をマージした直後に確認したいときは、Actions の画面から手動で実行できます（`workflow_dispatch`）。

ローカルでレポートを作るには、`make mutation-test` のあとに `uv run python scripts/mutation_report.py --out report.md` を実行します。

### issue の候補の直し方

テストファイルの単位（例: Lambda のルーティングと送信、CLI の引数）でまとめて 1 つの PR にします。候補ごとに、次のどちらかで解消します。

- **テストを足す**: ミュータントの差分を見て、その変更で結果が変わることを確かめるテストを書きます。ログの文言は固定せず、ログに出す値（`record.args`）を確かめるのは構いません。
- **等価なミュータントとして除く**: 変更しても振る舞いが変わらない（例: `data` を渡した `urllib.request.Request` の `method="POST"`）なら、その引数の行に `# pragma: no mutate` を付けます。理由はすぐ上の行にコメントで書きます（pragma の後ろに続けると、`block` などの指定と紛らわしくなるため）。pragma は付けた行の変更だけを止めるので、ほかの引数の変更も止めないよう、引数を 1 行ずつに分けてから付けます。

```python
request = urllib.request.Request(
    url,
    data=body,
    headers=headers,
    # data を渡すと urllib は POST で送るので、method を変えても振る舞いは同じ（明示のため）
    method="POST",  # pragma: no mutate
)
```

直ったかどうかは、全件を流し直さず、名前（ワイルドカード可）で絞って確認できます。名前を指定すると、前回の結果があっても実行し直します。

```bash
uv run mutmut run "nandemo_oshirase.lambda_function.x_route__mutmut_*"   # 関数の単位
uv run mutmut run "nandemo_oshirase.lambda_function.*"                    # モジュールの単位
uv run mutmut results                                                     # survived が消えたか
```

マージ後の週次の実行（または手動実行）で issue から消え、高・中が 0 件になれば issue は自動でクローズされます。

## Claude による PR のレビュー

develop への PR を作ると（下書きも含む）、Claude がレビューし、まとめとインラインコメントを1つのレビューとして付けます（`.github/workflows/claude-review.yml`）。レビューの処理と、重要度などの共通の観点は [zaki3mymy/actions](https://github.com/zaki3mymy/actions) の `claude-review.yml` に、このリポジトリだけの観点は [REVIEW.md](../REVIEW.md) にあります。

- 自動で動くのは、PR を作ったときの1回だけです。修正したあとにもう一度レビューしてほしいときは、リポジトリのオーナーが PR に `@claude review` とコメントします。
- `tf/` を変えた PR では、`## Terraform Plan` のコメントが付いたあとに `@claude review` とコメントします。自動のレビューは plan のコメントが付く前に始まるので、リソースの削除や作り直しを plan で確かめられないことがあるためです。
- 指摘は、直すか、直さない理由を返信して、スレッドを解決します。
- 必須チェックではないので、レビューが失敗してもマージできます。
- bot（Dependabot など）の PR とリリース PR は、自動ではレビューされません。
- フォークの PR は、`@claude review` とコメントしてもレビューされません。他人のコードを、Secrets を使うジョブで扱わないためです。

## 自動マージの判定

Claude のレビューが終わると、PR を自動でマージしてよいかが判定され、コメントされます（`.github/workflows/claude-review.yml` の `auto-merge-check` ジョブ）。今は判定を表示するだけで、マージは人がします。

次をすべて満たすと「自動でよい」、1つでも満たさないと「人が見る」と表示されます。

- develop 向けの PR で、下書きでも bot が作った PR でもない
- 変えたファイルが、すべて `auto-merge-check` ジョブの `allowed-paths` にある（`.github/` の下は、書いても「人が見る」になる）
- Claude のレビューが最新のコミットを見ていて、指摘も「確認できなかったこと」もない

CI の結果は判定に含まれません。必須チェックなので、失敗していればマージできないためです。

レビューのあとにプッシュしても、判定は更新されません。どのコミットの判定かは、コメントの「対象のコミット」で分かります。`@claude review` とコメントすると、最新のコミットで判定し直されます。

下書きを外しても、判定は更新されません。レビューのあとにコミットを足していなければ、Actions の画面で `Auto-merge check` のジョブだけを再実行すると、レビューをやり直さずに判定し直されます。

判定の処理は [zaki3mymy/actions](https://github.com/zaki3mymy/actions) の `auto-merge-check` にあり、手元で試す方法はその README に書いてあります。

## Dependabot の PR の自動マージ

条件を満たす Dependabot の PR は、CI が通ると自動でマージされます（[#171](https://github.com/zaki3mymy/nandemo-oshirase/issues/171)）。
CI（`.github/workflows/ci.yml`）の最後の `auto-merge` ジョブが判定し（[zaki3mymy/actions](https://github.com/zaki3mymy/actions) の `dependabot-auto-merge.yml`）、GitHub の auto-merge を予約します。
マージは、develop の ruleset の必須チェック（`CI result` と `label-pr-by-title / label-pr-by-title`）がそろった時点で GitHub が行います。

自動でマージされるのは、次をすべて満たす PR です。

- Dependabot が作った、develop 向けの PR
- `CI result` が成功している
- メジャーアップデートを含まない（グループの PR は、どれか 1 つでもメジャーなら対象外）
- terraform に影響がない（plan に差分がない。CI の対象のファイルが変わっておらず plan がスキップされた場合も含む）

条件を満たさない PR は、これまでどおり手でマージします。
一度予約したあとに条件を満たさなくなった場合（リベースで plan に差分が出たなど）は、次の CI で予約を解除します。
自動マージを止めたい PR は、PR の画面で「Disable auto-merge」を押します（ただし、Dependabot が PR を更新すると、条件を満たせば再び予約されます）。

auto-merge の予約は、ruleset の対象外にしていない GitHub App（merge の App）のトークンで行います。
`GITHUB_TOKEN` でマージすると push のイベントが発火せず、develop の CD が動かないためです。
App の Client ID と秘密鍵は、Dependabot secrets（`AUTO_MERGE_APP_CLIENT_ID`、`AUTO_MERGE_APP_PRIVATE_KEY`）に登録しています。
