# なんでもお知らせくん

任意のメッセージを LINE や Slack に送信するシンプルな通知API。

## できること

- **API でお知らせ**：`POST /notify` で、任意のメッセージを LINE に送ります。複数のメッセージもまとめて送れます。
- **宛先を選ぶ**：`POST /notify/{宛先名}` で、登録した LINE や Slack の宛先に送ります。
- **定時のお知らせ**：`oshirase` CLI で、「毎週月曜21時」のような定時のお知らせを登録できます。
- **安心して再送**：タイムアウトなどで結果が分からなくても、15分以内の同じリクエストは二重に送りません（Slack では[例外があります](docs/usage.md#再送)）。
- **送らずに確認（dry run）**：送信せずに、認証情報やメッセージを確認できます。LINE の月の送信数を使いません。
- **利用数の監視**：LINE の月の送信数と上限を Grafana Cloud で監視しています。
- **API ドキュメント**：`GET /docs` で、API のドキュメントを表示します。

## ドキュメント

- [使い方](docs/usage.md)：`POST /notify` の呼び出し方、宛先の選び方、dry run、`oshirase` CLI（定時お知らせと宛先の管理）
- [アーキテクチャ](docs/architecture.md)：利用するサービスの関連図、システム構成、再送（冪等性）の仕組み、定時お知らせの仕組み、LINE の利用数の監視
- [デプロイ](docs/deployment.md)：デプロイの前提、GitHub Secrets、LINE・Slack の認証情報、宛先の登録、本番のテレメトリ、CLI の IAM 権限
- [リリース](docs/release.md)：タグと GitHub リリース、PR タイトルの規約、バージョンの決め方
- [開発](docs/development.md)：開発環境の準備、コンテナでの動作確認、結合テスト
