# レビューの観点

Claude による PR のレビュー（[claude-review.yml](.github/workflows/claude-review.yml)）で、このリポジトリだけに当てはまる観点です。同じ指摘を人がくり返したら、ここに足します。

重要度、書き方、どのリポジトリでも見る点は、[zaki3mymy/actions](https://github.com/zaki3mymy/actions) の `claude-review.yml` のプロンプトに書いてあります。ここにはくり返しません。

## このリポジトリで避けたいこと

次のどれかが起きる変更は、「🔴 重要」にします。

- お知らせが届かない、または二重に届く
- dry run やテストで、本番の LINE に送信してしまう
- 秘密情報や AWS のアカウント ID が、ログ・トレース・リポジトリに出る（リポジトリは公開）
- エラーが起きても、ログ・メトリクス・CD のスモークテストで気づけない

## 特に注意して見る場所

- `src/nandemo_oshirase/`：LINE の API の失敗（タイムアウト、4xx、5xx）と再送の扱い。認証情報の扱い
- 片方だけ変えると壊れるもの
  - `src/nandemo_oshirase/collector.yaml` と `src/nandemo_oshirase_quota/collector.yaml`（コメント以外）
  - `cd.yml` の `on.push.paths` と `ci.yml` の `CD_PATHS`
  - API の振る舞いと、`openapi.yaml`・`docs/`
- PR の本文の「リスクと戻し方」：差分から分かるリスクや、revert だけでは戻らない変更が抜けていないか
