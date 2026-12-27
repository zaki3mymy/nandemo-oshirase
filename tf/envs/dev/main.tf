# OTel の Lambda レイヤー（コミュニティ製の Python 計装・Collector と、自前の計装）
module "otel_layers" {
  source = "../../modules/otel_layers"

  project_name = var.project_name
  stage_name   = "dev"

  # scripts/build-otel-instrumentations-layer.py の出力先
  otel_instrumentations_layer_zip_path = "${path.root}/../../../dist/otel-instrumentations-layer.zip"
}

module "notify" {
  source = "../../modules/notify"

  project_name          = var.project_name
  line_parameter_prefix = var.line_parameter_prefix
  log_level             = var.log_level
  stage_name            = "dev"
  memory_size           = 1024

  otel_layer_arns = module.otel_layers.layer_arns

  # Grafana Cloud に送るための Authorization ヘッダーの値を置いた SSM パラメータ（このリポジトリの外で作る）
  grafana_otlp_auth_parameter = "/app/nandemo-oshirase/dev/grafana-otlp-auth"
}

# LINE の当月の利用数と上限を取得して、Grafana Cloud にメトリクスを送る Lambda。
# dev は定時実行しない（CD のデプロイのあとに invoke して確かめるだけ。上限は prod と共有しているため）
module "nandemo_oshirase_quota" {
  source = "../../modules/nandemo_oshirase_quota"

  project_name          = var.project_name
  line_parameter_prefix = var.line_parameter_prefix
  log_level             = var.log_level
  stage_name            = "dev"
  memory_size           = 256

  otel_layer_arns = module.otel_layers.layer_arns

  grafana_otlp_auth_parameter = "/app/nandemo-oshirase/dev/grafana-otlp-auth"

  schedule_enabled = false
}
