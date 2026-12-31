# 開発で使うコマンドを、この Makefile のターゲットにまとめる。make だけを実行すると、一覧が出る。
# pre-commit のフックも、ここのターゲットを呼ぶ（手元と CI で同じコマンドを使うため）。
# 他のリポジトリのフックは、逆に、ここから pre-commit run で動かす。
#
# uv・pre-commit などのツールは flake.nix で管理する（nix develop か direnv で PATH に入る）。

.DEFAULT_GOAL := help

.PHONY: help
help: ## ターゲットの一覧を出す
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

.PHONY: test
test: ## 単体テストをする（カバレッジも出す）
	uv run pytest

.PHONY: mutation-test
mutation-test: ## ミューテーションテストをする（コードをわざと壊し、テストが失敗するかを確かめる。結果は uv run mutmut results）
	uv run mutmut run

.PHONY: lint
lint: ## lint をする（ruff。直せるものは直す）
	uv run ruff check --fix

.PHONY: fmt
fmt: ## コードを整形する（ファイルを書き換える）
	uv run ruff format

.PHONY: type-check
type-check: ## 型を検査する（ty）
	uv run ty check src/ tests/

.PHONY: actionlint
actionlint: ## GitHub Actions のワークフローの lint をする
	actionlint

.PHONY: tf-fmt
tf-fmt: ## Terraform を整形する（ファイルを書き換える）
	terraform fmt -recursive tf

TF_DIRS := tf/envs/prod tf/envs/dev

# デプロイ用に init した .terraform があると、-backend=false でもその backend（S3）に接続するので、データの置き場所を分ける
tf-validate: export TF_DATA_DIR := .terraform/validate

.PHONY: tf-validate
tf-validate: ## Terraform を検証する（backend の S3 には接続しない）
	@for dir in $(TF_DIRS); do \
		terraform -chdir=$$dir init -backend=false -input=false >/dev/null && \
		terraform -chdir=$$dir validate || exit 1; \
	done

.PHONY: tf-layout
tf-layout: ## Terraform のブロックを、決まったファイルに書いているかを検査する
	pre-commit run terraform-file-layout --all-files

# バージョンはここで固定する。手元に入れなくても動くよう、npx で取る
QUINT := npx --yes @informalsystems/quint@0.35.1
SPECS := $(wildcard specs/*.qnt)

# 追加のダウンロードが要らない typescript のバックエンドを使う
.PHONY: quint
quint: ## Quint の仕様を検査する（型、具体的な流れ、ランダムに選んだ状態遷移）
	@for spec in $(SPECS); do \
		$(QUINT) typecheck $$spec && \
		$(QUINT) test $$spec --backend typescript --max-samples 1 && \
		$(QUINT) run $$spec --backend typescript --invariants safety --max-samples 1000 --max-steps 40 --verbosity 1 || exit 1; \
	done

.PHONY: quint-verify
quint-verify: ## Quint の仕様を、すべての状態を調べて検証する（2分ほどかかる。Java 21 以上が必要）
	@for spec in $(SPECS); do \
		$(QUINT) verify $$spec --backend tlc --invariants safety || exit 1; \
	done

# 1つ目のフックが直して失敗しても、残りのフックを動かす
WHITESPACE_HOOKS := trailing-whitespace end-of-file-fixer mixed-line-ending

.PHONY: whitespace
whitespace: ## 行末の空白・ファイルの末尾の改行・改行コードをそろえる（直したファイルがあれば失敗する）
	@status=0; for hook in $(WHITESPACE_HOOKS); do \
		pre-commit run $$hook --all-files || status=1; \
	done; exit $$status

.PHONY: secrets
secrets: ## ステージした変更に、秘密情報がないかを検査する
	pre-commit run gitleaks-system --all-files

.PHONY: pre-commit
pre-commit: ## コミットのときの検査を、すべてのファイルにする（単体テストも動く）
	pre-commit run --all-files
