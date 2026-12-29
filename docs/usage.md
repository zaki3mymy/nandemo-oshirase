# 使い方

## POST /notify

```bash
curl -X POST <ENDPOINT> \
  -H "x-api-key: <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello!"}'
```

複数メッセージを送信する場合:

```bash
curl -X POST <ENDPOINT> \
  -H "x-api-key: <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"messages": ["1つ目", "2つ目", "3つ目"]}'
```

API の詳細は `GET /docs`（[openapi.yaml](../openapi.yaml)）を見てください。

### 宛先を選ぶ

パスの末尾に宛先の名前を付けると、その宛先に送ります。

```bash
curl -X POST <ENDPOINT>/rss \
  -H "x-api-key: <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello!"}'
```

- 名前を付けない `POST /notify` は、既定の LINE の宛先に送ります。
- リクエストの本文は、LINE でも Slack でも同じです。
- 登録されていない名前には `404` を返します。宛先の登録は [デプロイ](deployment.md#宛先の登録) を見てください。
- Slack の宛先では、メッセージ1件が1つの投稿になります。`*` や `<!channel>` は装飾やメンションにならず、そのままの文字で表示されます。1件が40,000文字（`&`・`<`・`>` は、エスケープ後の `&amp;`・`&lt;`・`&gt;` の長さで数える）を超えると、1件も送らずに `400` を返します。
- Slack がエラーを返したときは、`502` で `{"error": "Slack API error: not_in_channel"}` のように理由を返します。

### dry run

送信せずに動作を確認する場合:

```bash
curl -X POST <ENDPOINT> \
  -H "x-api-key: <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello!", "dry_run": true}'
```

`dry_run` が `true`（真偽値）のときは、送信しません。LINE の宛先では、LINE の認証情報の読み込み、メッセージの検証、バッチへの分割をします。そのうえで、LINE の [validate API](https://developers.line.biz/en/reference/messaging-api/#validate-message-objects-of-push-message)（`POST /v2/bot/message/validate/push`）で、チャネルアクセストークンとメッセージの形式を確認します。成功すると `200` で `{"message": "Dry run: would send 1 message(s) in 1 batch(es)"}` を返します。

- トークンが無効なときなど、LINE の validate API がエラーを返したときは、そのステータスコードと `{"error": "..."}` を返します。
- 送り先（`LINE_USER_ID`）が正しいかは確認できません。
- Slack の宛先では、Bot トークンの読み込みとメッセージの検証をしたあと、`auth.test` でトークンが有効かを確認します。Bot がチャンネルに投稿できるかは確認できません。成功すると `{"message": "Dry run: would send 1 message(s)"}` を返します。
- validate API は送信ではないので、LINE の月の送信数（無料プランは 200 通）を使いません。CD の動作確認は、dev・本番とも dry run で行います。

### 再送

同じリクエストを **15分以内** に再送したときは、送信済みのメッセージを LINE に送らず、最初のリクエストと同じレスポンスを返します。タイムアウト（LINE から応答がないときは `504` を返します）などで結果が分からないときは、15分以内であれば安心して再送できます。

- 同じリクエストとは、`messages`（または `message`）の内容と順番がすべて同じリクエストです。リクエスト元は区別しないので、別のシステムから同じ内容が届いたときも1回だけ送ります。
- 6件以上のメッセージは5件ずつに分けて送ります。途中で失敗したリクエストを再送すると、失敗した分から送り直します。
- 15分を過ぎた再送は、別のメッセージとして送ります。意図して同じメッセージを2回送りたいときは、15分以上あけてください。
- dry run は再送の判定に含めません。
- 宛先が違えば、内容が同じでも別のリクエストとして扱います。

Slack の宛先では、投稿に成功したと確認できたメッセージだけを、投稿から15分間は送りません。同じリクエストの処理中に届いたリクエストには、投稿せずに `503` を返すので、時間をおいて再送してください。

Slack から応答がなく（`504` など）、実際には投稿されていたときは、再送すると同じメッセージが二重に投稿されます。定時お知らせは失敗すると自動で1回リトライされるので、再送していなくても二重に投稿されることがあります。

仕組みは [アーキテクチャ](architecture.md#再送冪等性) を見てください。

## `oshirase` CLI

### 定時お知らせの管理

「毎週月曜21時に『明日は燃えるゴミです』」のような定時のお知らせを登録します。仕組みは [アーキテクチャ](architecture.md#定時お知らせ) を見てください。

```bash
# 追加
uv run oshirase schedule add gomi-moeru --weekly mon --at 21:00 -m "明日は燃えるゴミです"
uv run oshirase schedule add shigen --weekly wed --nth 2 --at 21:00 -m "明日は資源ごみです"  # 毎月第2水曜
uv run oshirase schedule add morning --daily --at 7:00 -m "おはよう" -m "傘を忘れずに"       # 複数メッセージ
uv run oshirase schedule add monthly --cron "0 8 1 * ? *" -m "月初の作業"                   # cron式を直接指定

# 一覧・詳細
uv run oshirase schedule list
uv run oshirase schedule show gomi-moeru

# 変更（指定した項目だけ変わる）
uv run oshirase schedule update gomi-moeru --at 20:30
uv run oshirase schedule update gomi-moeru -m "明日は燃えるゴミの日です"

# 一時停止・再開・削除
uv run oshirase schedule disable gomi-moeru
uv run oshirase schedule enable gomi-moeru
uv run oshirase schedule delete gomi-moeru

# 今すぐ送って動作確認
uv run oshirase schedule send gomi-moeru

# 宛先を選ぶ（省略すると、既定の LINE の宛先に送る）
uv run oshirase schedule add standup --weekly mon --at 9:00 -m "朝会です" --to team
uv run oshirase schedule update standup --to rss
uv run oshirase schedule update standup --to-default  # 既定の LINE の宛先に戻す

# dry run（時刻になっても送信せず、認証情報などの確認だけにする）
uv run oshirase --env dev schedule add check --daily --at 9:00 -m "動作確認" --dry-run
uv run oshirase --env dev schedule update check --no-dry-run  # 解除（--dry-run で再び dry run）
```

- 曜日は `mon,thu` のほか `月,木` でも指定できます。
- 名前に使えるのは英数字と `- _ .` だけです（EventBridge Scheduler の制約）。
- 「第1・第3水曜」のように1つの式で表せないものは、`shigen-1` と `shigen-3` のように2件に分けて登録します。
- `--to` の宛先が登録されているかは、`schedule add` や `update` では確認しません。`send` で確認できます（実際に送信します。送信せずに確認するには、先に `--dry-run` を付けます）。
- 時刻はタイムゾーン `Asia/Tokyo` で解釈します。変えたい場合は `--timezone` を指定します。
- `--dry-run` のお知らせは、`list` と `show` で `[dry run]` と表示されます。`send` でも送信しません。dry run は LINE の月の送信数を使わないので、CD の動作確認はこれで行います。
- 共通オプション（`--env dev`、`--profile`、`--region`）はサブコマンドより前に書きます。例：`uv run oshirase --env dev schedule list`。`OSHIRASE_ENV` 環境変数で既定の環境を変えることもできます。

### 宛先の管理

`POST /notify/{宛先名}` と `--to` で使う宛先を管理します。

```bash
# 追加（Slack はチャンネル ID、LINE はユーザー ID かグループ ID）
uv run oshirase dest add rss --slack C0123456789
uv run oshirase dest add family --line C0123456789abcdef0123456789abcdef

# 一覧・送り先の変更・削除
uv run oshirase dest list
uv run oshirase dest update rss --slack C9876543210
uv run oshirase dest delete rss
```

- 名前に使えるのは、英小文字・数字・`-`・`_` の32文字以内です（先頭は英小文字か数字）。
- 追加した宛先は、デプロイしなくてもすぐに使えます。変更と削除は、反映まで最長15分かかります。
- 削除した宛先と同じ名前で追加し直したときも、最長15分は前の送り先に送られます。送り先を変えるときは `dest update` を使ってください。
- 定時お知らせが使っている宛先は削除できません。先に `schedule update` で宛先を変えてください。
- `POST /notify/{宛先名}` の呼び出し元が残っているかは、CLI では分かりません。削除する前に確認してください。
- Slack の宛先を使うには、[Bot トークンの登録](deployment.md#slack-の-bot-トークンssm-parameter-store)も必要です。

CLI を実行する AWS 認証情報に必要な IAM 権限は、[デプロイ](deployment.md#cli-の実行に必要な-iam-権限) にまとめています。
