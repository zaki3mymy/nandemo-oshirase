# アーキテクチャ

## システム構成

```mermaid
flowchart LR
  client[クライアント] -->|POST /notify<br>POST /notify/宛先名<br>GET /docs| apigw[API Gateway]
  line_platform[LINE プラットフォーム] -->|POST /webhook| apigw
  apigw --> notify[Lambda<br>nandemo-oshirase]
  cli[oshirase CLI] -->|スケジュールを登録| scheduler[EventBridge Scheduler<br>reminders]
  scheduler -->|非同期 invoke| notify
  notify -->|再送キー| ddb[(DynamoDB<br>retry-keys)]
  notify -->|認証情報・宛先| ssm[(SSM Parameter Store)]
  notify -->|push / validate| line[LINE Messaging API]
  notify -->|chat.postMessage / auth.test| slack[Slack Web API]
  quota_scheduler[EventBridge Scheduler<br>quota（prod のみ）] --> quota[Lambda<br>nandemo-oshirase-quota]
  quota -->|quota / consumption| line
  notify -.->|OTLP| grafana[Grafana Cloud]
  quota -.->|OTLP| grafana
```

| コンポーネント | 役割 |
|---|---|
| API Gateway | `POST /notify`・`POST /notify/{宛先名}`（API キーが必要）、`GET /docs`、`POST /webhook`（LINE プラットフォームから呼ばれる）を Lambda に渡す |
| Lambda `{env}-nandemo-oshirase`（`src/nandemo_oshirase`） | メッセージを LINE や Slack に送る。API Gateway と EventBridge Scheduler の両方から呼ばれる |
| DynamoDB `{env}-nandemo-oshirase-retry-keys` | [再送](#再送冪等性)のための再送キーと、Slack に投稿済みの記録を15分間保存する |
| SSM Parameter Store | LINE・Slack の認証情報と、[宛先](#宛先)の設定。Lambda が実行時に読む（[デプロイ](deployment.md)） |
| EventBridge Scheduler `{env}-nandemo-oshirase-reminders` | [定時お知らせ](#定時お知らせ)のスケジュール。`oshirase` CLI（`src/oshirase_cli`）が登録する |
| Lambda `{env}-nandemo-oshirase-quota`（`src/nandemo_oshirase_quota`） | [LINE の利用数](#line-の利用数の監視)を取得して Grafana Cloud に送る |
| Grafana Cloud | トレース・メトリクス・ログの送り先（[デプロイ](deployment.md)） |

インフラは `tf/` の Terraform で管理しています。

## 宛先

`POST /notify/{宛先名}` と、宛先を付けた定時お知らせは、宛先名から SSM パラメータ `/app/nandemo-oshirase/<env>/destinations/<宛先名>` を読み、その `service` の値で LINE か Slack かを決めます。宛先の名前はコードにも Terraform にも書かないので、宛先を足すときに実装の変更もデプロイも要りません（[宛先の登録](deployment.md#宛先の登録)）。

- 宛先ごとにパラメータを分けています。1つにまとめると、書き間違えたときにすべての宛先に送れなくなるためです。
- 名前で1件読むだけなので、DynamoDB のテーブルは使いません。

## 再送（冪等性）

利用者から見た振る舞いは [使い方](usage.md#再送) を見てください。

5件ずつのまとまりごとに、LINE の再送キー（`X-Line-Retry-Key`）を DynamoDB に15分間保存し、再送では同じ再送キーで LINE に送ります。送信済みの再送キーなら LINE は送らずに `409` を返すので、送信済みとして扱います。同時に届いたリクエストも、DynamoDB の条件付き書き込みで同じ再送キーになります。

Slack の `chat.postMessage` には、LINE の再送キーにあたる公開の仕組みがありません。そのため、メッセージごとに同じテーブルに記録します。投稿の前に「投稿中」（35秒で期限切れ）と記録し、その間に届いた同じリクエストには、投稿せずに `503` を返します。投稿に成功したら「投稿済み」（15分）に書き換え、15分以内の再送では投稿しません。投稿の前に「投稿済み」と記録すると、結果が分からないまま失敗したメッセージが、再送しても届かなくなります。届かないことを避けるため、まれに二重に投稿されることは許容しています。

二重配信を防ぐ仕様は、[Quint](https://quint-lang.org/) で書いて検証しています。守る性質と、許容している場合の具体的な流れは、[LINE の仕様](../specs/lineDelivery.qnt) と [Slack の仕様](../specs/slackDelivery.qnt) を見てください。検証しているのは仕様で、実装が仕様のとおりかは確かめていません。この仕組みを変えるときは、仕様も合わせて直します（[仕様の検証](development.md#仕様の検証)）。

## 定時お知らせ

定時のお知らせは、EventBridge Scheduler から Lambda を直接 invoke して送ります（使い方は [使い方](usage.md#定時お知らせの管理)）。

送信時刻とメッセージは AWS 上の EventBridge Scheduler にだけ保存され、このリポジトリや Terraform state には残りません。Terraform が管理するのはスケジュールグループ（`{env}-nandemo-oshirase-reminders`）と Scheduler 用 IAM ロールだけです。

- スケジュールは Lambda に `{"source": "nandemo-oshirase.scheduler", "messages": [...]}` を非同期で invoke します。`--dry-run` のお知らせは `"dry_run": true` も付き、Lambda は [POST /notify の dry run](usage.md#dry-run) と同じく 確認するだけで送信しません。`--to` のお知らせは `"destination": "<宛先名>"` も付きます。
- 送信に失敗すると Lambda はエラーになり、1回だけリトライします。1時間以上遅れたお知らせは送りません。
- リトライでは、[再送](#再送冪等性)と同じく送信済みのメッセージを送りません。ただし Slack の宛先では、応答がなく結果が分からないメッセージを、リトライでもう一度投稿することがあります。

## LINE の利用数の監視

LINE の月の送信数の上限（無料プランは 200 通）に近づいていることに気づけるよう、当月の利用数と上限を Grafana Cloud で監視しています。

- 別の Lambda（`{env}-nandemo-oshirase-quota`、コードは `src/nandemo_oshirase_quota`）が、LINE の [quota](https://developers.line.biz/ja/reference/messaging-api/#get-quota) と [quota/consumption](https://developers.line.biz/ja/reference/messaging-api/#get-consumption) の API を呼び、OTel のメトリクスとして送ります。どちらも読み取りだけなので、送信数は使いません。

  | メトリクス（Prometheus） | 値 |
  |---|---|
  | `line_quota_consumption` | 当月に送ったメッセージの数（概算。LINE Official Account Manager から送った分も含む） |
  | `line_quota_limit` | 当月の上限の目安（上限が設定されていないときは送らない） |

- 定時実行は **prod だけ**で、毎日 23:55（Asia/Tokyo）に取得します。dev と prod は同じ LINE チャネル（同じ上限）を使っているためです。dev には定時実行がなく、CD のデプロイのあとに1回呼ぶだけです。
- dev と prod は同じ値を送るので、Grafana では **環境をまたいで足さず**、`deployment_environment_name="prod"` の値だけを使います。値は Lambda の実行環境ごとに別の系列（`service_instance_id`）になるので、`max by (deployment_environment_name) (...)` でまとめてから最新の値を取ります。
