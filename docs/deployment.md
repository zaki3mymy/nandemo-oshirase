# デプロイ

mainブランチへのマージ時にGitHub Actionsで自動デプロイされます。

## 前提：API Gateway のアカウント設定

API Gateway がログを CloudWatch Logs に書くためのロールは、AWS のアカウントとリージョンに1つしかない設定のため、このリポジトリでは管理していません。この設定がないとステージのアクセスログを有効にできず apply が失敗するので、新しいアカウント・リージョンにデプロイするときは、先にアカウント側で設定しておいてください。

## GitHub Secrets

以下のシークレットを設定してください:

| Secret | 説明 |
|--------|------|
| `AWS_ROLE_ARN` | OIDC認証用のIAMロールARN |
| `TERRAFORM_STATE_BUCKET` | Terraform state用S3バケット名 |
| `GRAFANA_TEMPO_URL` | Tempo の API の URL（Environment `develop` だけ） |
| `GRAFANA_TEMPO_AUTH` | Tempo の API の Authorization ヘッダーの値（Environment `develop` だけ） |
| `CLAUDE_CODE_OAUTH_TOKEN` | [Claude による PR のレビュー](development.md#claude-による-pr-のレビュー)で使うトークン。`claude setup-token` で発行する |

`GRAFANA_TEMPO_URL`・`GRAFANA_TEMPO_AUTH` は、dev の CD のスモークテストが、POST /notify の呼び出しのトレースにコールドスタートの初期化の span が入っているかを Tempo で確かめるのに使います。トークンのスコープは `traces:read` だけです。

## デプロイ用の IAM ロールに必要な権限

`AWS_ROLE_ARN` のロールには、Terraform が作るリソースを管理する権限が必要です。[再送](architecture.md#再送冪等性)のために DynamoDB のテーブル（`{env}-nandemo-oshirase-retry-keys`）を作ります。ロールの権限を絞っている場合は、`dynamodb:CreateTable`、`DescribeTable`、`UpdateTable`、`DeleteTable`、`UpdateTimeToLive`、`DescribeTimeToLive`、`DescribeContinuousBackups`、`ListTagsOfResource`、`TagResource`、`UntagResource` も許可してください。

LINE の利用数を取得する Lambda（[アーキテクチャ](architecture.md#line-の利用数の監視)）のために、`{env}-nandemo-oshirase-quota` の関数・IAM ロール・ロググループを作ります。prod では、さらにスケジュールグループ（`prod-nandemo-oshirase-quota`）・スケジュール・Scheduler 用の IAM ロールを作ります。また、CD は apply のあとにこの関数を1回 invoke して動作を確かめるので、ロールの権限を絞っている場合は `lambda:InvokeFunction`（`{env}-nandemo-oshirase-quota`）も許可してください。

## LINE の認証情報（SSM Parameter Store）

LINE のチャネルアクセストークンと通知先のユーザーIDは、環境ごとに SSM Parameter Store の SecureString（AWS管理キー `aws/ssm`）に置き、Lambda が実行時に読み込みます。値は Terraform の state、Lambda の環境変数、GitHub の Secrets のいずれにも置きません。パラメータは Terraform の外で作成してください。

| 環境 | パラメータ |
|---|---|
| dev | `/app/nandemo-oshirase/dev/line-channel-token`、`/app/nandemo-oshirase/dev/line-user-id` |
| prod | `/app/nandemo-oshirase/prod/line-channel-token`、`/app/nandemo-oshirase/prod/line-user-id` |

LINE の利用数を取得する Lambda（`{env}-nandemo-oshirase-quota`）も、同じ環境の `line-channel-token` を読みます（`line-user-id` は読みません）。

```bash
aws ssm put-parameter --type SecureString --name /app/nandemo-oshirase/prod/line-channel-token --value '...'
aws ssm put-parameter --type SecureString --name /app/nandemo-oshirase/prod/line-user-id --value '...'
```

- パス（`/app/nandemo-oshirase/<env>`）は、Terraform の変数 `line_parameter_prefix` で変更できます。変更するときは、`oshirase` CLI の `Config.destination_path`（`src/oshirase_cli/main.py`）も同じパスに変えてください。変えないと、CLI で登録した宛先を Lambda が見つけられません。
- Lambda は読み込んだ値を15分間キャッシュします。値を更新した場合、デプロイし直さなくても最長15分で反映されます。
- ローカル実行（podman-compose）では、`.env.local` の `LINE_CHANNEL_TOKEN` と `LINE_USER_ID` が直接使われます（SSM は参照しません）。

## Slack の Bot トークン（SSM Parameter Store）

Slack の宛先を使う環境では、Bot トークンを SecureString で置きます。Slack の宛先を使わない環境では要りません。

1. [Slack アプリ](https://api.slack.com/apps)を作り、Bot Token Scopes に `chat:write` を足して、ワークスペースにインストールします。
2. Bot User OAuth Token（`xoxb-...`）を置きます。

```bash
aws ssm put-parameter --type SecureString --name /app/nandemo-oshirase/prod/slack-bot-token --value 'xoxb-...'
```

3. 送り先のチャンネルに Bot を招待します（`/invite @<アプリ名>`）。

## 宛先の登録

宛先は `oshirase dest add` で登録します（[使い方](usage.md#宛先の管理)）。[宛先](architecture.md#宛先)ごとに、`/app/nandemo-oshirase/<env>/destinations/<宛先名>` に次の JSON が保存されます。

| 送り先 | 値 | ID の確認方法 |
|---|---|---|
| Slack のチャンネル | `{"service": "slack", "channel": "C0123456789"}` | チャンネルの詳細の一番下 |
| LINE のユーザーまたはグループ | `{"service": "line", "to": "C..."}` | [LINE の送り先の ID を調べる](#line-の送り先の-id-を調べる) |

- 追加・変更・削除が反映されるまでの時間は、[使い方](usage.md#宛先の管理)を見てください。
- 登録したら、`POST /notify/<宛先名>` で実際に1件送って確認してください。dry run では、送り先が正しいかは確認できません。

### LINE の送り先の ID を調べる

LINE のユーザーやグループの ID は、LINE からの Webhook を受け取った Lambda のログで調べます。そのための `POST /webhook` は、ふだん使わず、API キーなしで公開されるので、Terraform でコメントアウトしています。新しい ID を調べるときは、次のように一時的に戻します。

1. `tf/modules/notify/main.tf` のコメントに従って `webhook` のコメントアウトをすべて外し、調べる環境にデプロイします（prod なら、[リリース](release.md)まで行います）。
2. LINE Developers コンソールで、Webhook URL を確かめて「Webhookの利用」をオンにします。
3. ボットにメッセージを送る（グループならボットを招待して発言する）と、Lambda のログに `Webhook source: ...` と ID が出ます。
4. 調べ終わったら「Webhookの利用」をオフにし、コメントアウトに戻して、同じ環境にもう一度デプロイします。デプロイするまでは、誰でも呼び出せるままです。

`POST /webhook` は LINE の[署名](https://developers.line.biz/ja/docs/messaging-api/verify-webhook-signature/)を検証しないので、ログの ID は偽物のことがあります。公開し続ける場合は、先に署名の検証を実装してください。

## 本番環境のOTelテレメトリ

Lambdaには OTel の Python計装レイヤーと Collectorレイヤー（どちらも [opentelemetry-lambda](https://github.com/open-telemetry/opentelemetry-lambda) のコミュニティ製）をアタッチしています。アプリが送ったトレース・メトリクス・ログを Collector が受け取り、Grafana Cloud に OTLP で送ります。

Lambda のランタイムの Python は、コミュニティの Python計装レイヤーを作った Python（今は 3.14）と同じバージョンにしています。違うとレイヤーの `.pyc` が使われず、コールドスタートのたびにコンパイルし直すので遅くなります（経緯は #162）。レイヤーを上げるときは、そのタグの `python/src/otel/Dockerfile` の Python のバージョンも確認してください。

| テレメトリ | バックエンド | 確認方法 |
|---|---|---|
| トレース | Grafana Cloud（Tempo） | Grafana の Explore（データソース: Tempo） |
| メトリクス | Grafana Cloud（Prometheus 互換） | Grafana の Explore（データソース: Prometheus） |
| ログ | Grafana Cloud（Loki） | Grafana の Explore（データソース: Loki）。`{service_name="nandemo-oshirase"}` で絞り込む |

- Collectorの設定は `src/nandemo_oshirase/collector.yaml` にまとめており、デプロイ時にLambdaのデプロイパッケージへ含まれます。
- LINE の利用数を取得する Lambda（`{env}-nandemo-oshirase-quota`）も同じ構成で、`service.name` は `nandemo-oshirase-quota` です。Collector の設定は `src/nandemo_oshirase_quota/collector.yaml`（送信の Lambda と同じ内容）です。
- 環境は、リソース属性 `deployment.environment.name`（と `deployment.environment`）の `dev`・`prod` で区別します。
- コールドスタートのときは、実行環境の初期化が `init <関数名>`（属性 `faas.coldstart=true`）という span になり、そのとき呼ばれた実行と同じトレースに入ります（Collector の `telemetryapi` receiver と `coldstart` processor）。また、初回の boto3 のクライアントの作成は `create_ssm_client`・`create_dynamodb_client` という span になります。
- Lambda の計装が付ける属性のうち、API Gateway のホスト（`net.host.name`）、AWS のアカウント ID（`cloud.account.id`）、関数の ARN（`cloud.resource_id`）は、Collector で消してから送ります（`attributes/redact`・`resource/redact`）。
- メトリクスは累積値（cumulative）で送ります。Lambda の実行環境が作り直されるとカウンタは 0 から数え直すので、Grafana では `increase()` や `rate()` で集計してください。
- ログは、アプリの `logging` のログを `opentelemetry-instrumentation-logging`（自前の計装のレイヤー）が OTel のログにして送ります。ログにはそのときの span の `trace_id`・`span_id` が付くので、Grafana でトレースとログを行き来できます。CloudWatch Logs にも今までどおり出ます。
- Lambda の計装は、実行の終わりにトレースとメトリクスしか flush しません。ログは SDK がまとめて送るので、そのままでは応答を返したあとに実行環境が凍結され、次の呼び出しまで送られない（実行環境が止まると失われる）ことがあります。そのため、`lambda_handler` の最後でログを flush しています（`lambda_function.py` の `flush_logs`）。
- ログの本文は、ARN の中の AWS のアカウント ID を Collector で `***` に置き換えてから送ります（`transform/redact_log_body`。例: スケジュールからの呼び出しのログの `schedule_arn`）。CloudWatch Logs には元のまま出ます。ほかはそのまま送るので、送り先の LINE のユーザー ID（`user_id=...`・webhook の `userId=...`）も含まれます。
- トレースも、span の属性・ステータス・イベント（例外の文面とスタックトレース）の ARN の中のアカウント ID を `***` に置き換えてから送ります（`transform/redact_traces`。例: `scheduler.schedule_arn`、AWS の API の権限不足のエラー）。

### 自前の計装のレイヤー

コミュニティの Python計装レイヤーには、次の計装が入っていません。そのため、これらを入れたレイヤーを自前で作り、コミュニティのレイヤーに重ねています（`tf/modules/otel_layers/main.tf` の `aws_lambda_layer_version.otel_instrumentations`）。

| 計装 | 無いと |
|---|---|
| `opentelemetry-instrumentation-urllib` | LINE API の呼び出しの span が出ない |
| `opentelemetry-instrumentation-logging` | `logging` のログが OTel のログとして送られない |

- zip は `scripts/build-otel-instrumentations-layer.py` で作ります（CI の terraform-plan と CD で、Terraform の前に実行します）。依存するパッケージはコミュニティのレイヤーにあるので、これらの計装だけを `--no-deps` で入れます。計装を足すときは、スクリプトの `PACKAGES` と `pyproject.toml` の両方に足します。同じバージョンなら zip のハッシュは変わらないので、レイヤーは作り直されません。
- バージョンは `uv.lock` のものを使います。`pyproject.toml` の OTel の依存は、コミュニティの Python計装レイヤー（タグの `requirements.txt`）と同じバージョンに `==` で固定しています（ローカルと本番のバージョンをそろえるため）。Dependabot では OTel のパッケージを上げません（`.github/dependabot.yml` の `ignore`）。
- レイヤーの ARN（コミュニティの2つと自前の1つ）は `tf/modules/otel_layers` にまとめ、重ねる順番もそこで決めています。Lambda のモジュールは、その output の `layer_arns` をそのまま `layers` に渡します。
- コミュニティのレイヤーの新しいバージョンは、`.github/workflows/update-otel-lambda-layers.yml` が見つけて、`tf/modules/otel_layers/main.tf` の ARN と `pyproject.toml`・`uv.lock` の OTel の依存を一緒に上げる PR を develop に作ります。opentelemetry-lambda のリリースは feed-release-invoke-workflow の `repository_dispatch`（`otel-lambda-release`）で知り、取りこぼしに備えて週1回の `schedule` でも確認します。

### Grafana Cloud の認証情報

Grafana Cloud に送るための Authorization ヘッダーの値（`Basic <base64(スタックの ID:トークン)>`）は、環境ごとに SSM Parameter Store の SecureString（AWS管理キー `aws/ssm`）に置かれている前提です。パラメータはこのリポジトリの外で作成・管理します。

トークン（Access Policy）には、`traces:write`・`metrics:write`・`logs:write` の権限が要ります。`logs:write` が無いと、ログの送信だけが 401/403 で失敗します。

| 環境 | パラメータ |
|---|---|
| dev | `/app/nandemo-oshirase/dev/grafana-otlp-auth` |
| prod | `/app/nandemo-oshirase/prod/grafana-otlp-auth` |

Collectorレイヤーは SSM Parameter Store を読めないため、Terraform がこのパラメータを読み、Lambda の環境変数 `GRAFANA_CLOUD_OTLP_AUTH` に渡します。そのため、LINE の認証情報と違い、**この値は Terraform の state と Lambda の環境変数に残ります**。送信先（`GRAFANA_CLOUD_OTLP_ENDPOINT`）は秘密ではないので、Terraform の変数 `grafana_otlp_endpoint` に直接書いています。値は、Grafana Cloud のスタックの OTLP の URL に `/otlp` を付けたものです。

パラメータの値が変わったとき（トークンを作り直したときなど）は、このリポジトリでもう一度 apply すると、Lambda の環境変数が新しい値に変わります。

## dev のデプロイが失敗したとき

develop の CD が失敗すると、最後にマージされた PR に、オーナー宛てのコメントが付きます（`.github/workflows/cd.yml` の `notify-failure`）。コメントには、失敗したジョブ、原因の候補の PR、やり直し方と戻し方が書かれます。

- 戻すときは、前に成功した CD を再実行するのではなく、PR を Revert します。CD の再実行では develop のコードが壊れたまま残り、次のマージでまた失敗します。
- ワークフローの書き方の間違いなどで CD が起動できなかったときは、コメントは付きません。Actions の画面で確かめてください。

## CLI の実行に必要な IAM 権限

CLI を実行する AWS 認証情報には、次の権限が必要です。

| 権限 | 対象 |
|---|---|
| `scheduler:CreateSchedule` / `GetSchedule` / `UpdateSchedule` / `DeleteSchedule` | `arn:aws:scheduler:*:*:schedule/{env}-nandemo-oshirase-reminders/*` |
| `scheduler:ListSchedules` | `*` |
| `iam:PassRole` | `{env}-nandemo-oshirase-scheduler-role` |
| `sts:GetCallerIdentity` | `*` |
| `ssm:GetParametersByPath` / `GetParameter` / `PutParameter` / `DeleteParameter`（`dest` を使う場合のみ） | `arn:aws:ssm:*:*:parameter/app/nandemo-oshirase/{env}/destinations` と、その下の `/*` |
| `lambda:InvokeFunction`（`schedule send` を使う場合のみ） | `{env}-nandemo-oshirase-function` |
