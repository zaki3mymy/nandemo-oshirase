locals {
  name_prefix = "${var.stage_name}-${var.project_name}"

  permissions_boundary_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/${var.project_name}-boundary"

  # LINE の認証情報は SSM Parameter Store（SecureString、AWS管理キー）に Terraform の外で作成し、
  # Lambda が実行時に読む。値を state に残さないため、data "aws_ssm_parameter" は使わない。
  line_channel_token_parameter = "${var.line_parameter_prefix}/line-channel-token"
  line_user_id_parameter       = "${var.line_parameter_prefix}/line-user-id"

  # Slack の Bot トークンと、宛先ごとの設定も同じ場所に置く。宛先を足すときにデプロイしなくて済むよう、
  # 宛先の名前は Terraform に書かず、Lambda がリクエストの宛先名からパラメータ名を組み立てる
  slack_bot_token_parameter    = "${var.line_parameter_prefix}/slack-bot-token"
  destination_parameter_prefix = "${var.line_parameter_prefix}/destinations"
}

# Grafana Cloud に OTLP で送るための Authorization ヘッダーの値（Basic <base64(スタックの ID:トークン)>）。
# 環境ごとに SSM Parameter Store に置かれている（このリポジトリの外で管理する）。
# Lambda の Collector レイヤーは SSM を読めないため、ここで読んで Lambda の環境変数に渡す。
# LINE の認証情報と違い、この値は Terraform の state と Lambda の環境変数に残る（docs/deployment.md 参照）
data "aws_ssm_parameter" "grafana_otlp_auth" {
  name = var.grafana_otlp_auth_parameter
}

data "aws_region" "current" {}

data "archive_file" "lambda_zip" {
  type        = "zip"
  source_dir  = "${path.module}/../../../src/nandemo_oshirase"
  output_path = "${path.module}/lambda.zip"
}

resource "aws_iam_role" "lambda_role" {
  name = "${local.name_prefix}-lambda-role"

  # 権限の上限。上限のポリシーはこのリポジトリの外で管理する
  permissions_boundary = local.permissions_boundary_arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_basic_execution" {
  role       = aws_iam_role.lambda_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# AWS管理キー（aws/ssm）で暗号化された SecureString なので kms:Decrypt は不要
resource "aws_iam_role_policy" "lambda_read_line_credentials" {
  name = "${local.name_prefix}-read-line-credentials"
  role = aws_iam_role.lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = ["ssm:GetParameters", "ssm:GetParameter"]
        Effect = "Allow"
        Resource = [
          for name in [
            local.line_channel_token_parameter,
            local.line_user_id_parameter,
            local.slack_bot_token_parameter,
            "${local.destination_parameter_prefix}/*",
          ] :
          "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter${name}"
        ]
      }
    ]
  })
}

# 同じリクエストの再送で二重に届かないように、LINE の再送キー（X-Line-Retry-Key）と Slack の投稿の記録を置くテーブル。
# 項目は最長 15 分で期限切れになる（期限切れの判定は Lambda が expires_at で行い、TTL は掃除のため）
resource "aws_dynamodb_table" "retry_keys" {
  name         = "${local.name_prefix}-retry-keys"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_iam_role_policy" "lambda_retry_keys" {
  name = "${local.name_prefix}-retry-keys"
  role = aws_iam_role.lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # 条件付きの PutItem で、既存の項目を ReturnValuesOnConditionCheckFailure で読む
        Action   = ["dynamodb:PutItem", "dynamodb:GetItem"]
        Effect   = "Allow"
        Resource = aws_dynamodb_table.retry_keys.arn
      }
    ]
  })
}

resource "aws_lambda_function" "notify" {
  filename         = data.archive_file.lambda_zip.output_path
  function_name    = "${local.name_prefix}-function"
  role             = aws_iam_role.lambda_role.arn
  handler          = "lambda_function.lambda_handler"
  source_code_hash = data.archive_file.lambda_zip.output_base64sha256
  runtime          = "python3.14"
  timeout          = 30
  memory_size      = var.memory_size

  # OTel の Lambda レイヤー（Python 計装・Collector・自前の計装）。tf/modules/otel_layers で作り、順番もそこで決める。
  # コレクターは OTLP を受けて、Grafana Cloud に otlphttp で送る（collector.yaml）
  # AWS_LAMBDA_EXEC_WRAPPER（下記environment）でPython計装レイヤーがlambda_handlerをラップする
  layers = var.otel_layer_arns

  # X-Ray にはトレースを送らない（Grafana Cloud に送る）。
  # ブロックを消すだけでは今の設定（Active）が残るため、PassThrough を明示する
  tracing_config {
    mode = "PassThrough"
  }

  environment {
    variables = {
      LINE_CHANNEL_TOKEN_PARAM           = local.line_channel_token_parameter
      LINE_USER_ID_PARAM                 = local.line_user_id_parameter
      SLACK_BOT_TOKEN_PARAM              = local.slack_bot_token_parameter
      DESTINATION_PARAM_PREFIX           = local.destination_parameter_prefix
      RETRY_KEY_TABLE_NAME               = aws_dynamodb_table.retry_keys.name
      LOG_LEVEL                          = var.log_level
      AWS_LAMBDA_EXEC_WRAPPER            = "/opt/otel-handler"
      OPENTELEMETRY_COLLECTOR_CONFIG_URI = "/var/task/collector.yaml"
      OTEL_SERVICE_NAME                  = "nandemo-oshirase"
      # 環境（dev・prod）。Grafana で環境ごとに絞り込むために付ける。
      # deployment.environment.name は新しいセマンティック規約の名前で、古い名前も一緒に付けておく
      OTEL_RESOURCE_ATTRIBUTES = "deployment.environment.name=${var.stage_name},deployment.environment=${var.stage_name}"
      OTEL_TRACES_EXPORTER     = "otlp"
      OTEL_METRICS_EXPORTER    = "otlp"
      # logging のログを OTel のログとして送る（自前のレイヤーの opentelemetry-instrumentation-logging が
      # ルートロガーにハンドラーを付ける）。ログは実行の終わりに lambda_function.py で flush する
      OTEL_LOGS_EXPORTER = "otlp"
      # メトリクスは SDK の既定の cumulative（累積値）で送る（Grafana Cloud は Prometheus 互換で累積値を前提にする）
      # collector.yaml が読む、Grafana Cloud の OTLP の送信先と Authorization ヘッダーの値
      GRAFANA_CLOUD_OTLP_ENDPOINT = var.grafana_otlp_endpoint
      GRAFANA_CLOUD_OTLP_AUTH     = data.aws_ssm_parameter.grafana_otlp_auth.value
    }
  }
}

resource "aws_cloudwatch_log_group" "lambda_logs" {
  name              = "/aws/lambda/${aws_lambda_function.notify.function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "api_gateway_logs" {
  name              = "API-Gateway-Execution-Logs_${aws_api_gateway_rest_api.api.id}/${var.stage_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_api_gateway_rest_api" "api" {
  name        = "${local.name_prefix}-api"
  description = "API for LINE notification service"

  endpoint_configuration {
    types = ["REGIONAL"]
  }
}

resource "aws_api_gateway_resource" "notify" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_rest_api.api.root_resource_id
  path_part   = "notify"
}

resource "aws_api_gateway_method" "notify_post" {
  rest_api_id      = aws_api_gateway_rest_api.api.id
  resource_id      = aws_api_gateway_resource.notify.id
  http_method      = "POST"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "lambda_integration" {
  rest_api_id             = aws_api_gateway_rest_api.api.id
  resource_id             = aws_api_gateway_resource.notify.id
  http_method             = aws_api_gateway_method.notify_post.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.notify.invoke_arn
}

resource "aws_api_gateway_resource" "notify_destination" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.notify.id
  path_part   = "{destination}"
}

resource "aws_api_gateway_method" "notify_destination_post" {
  rest_api_id      = aws_api_gateway_rest_api.api.id
  resource_id      = aws_api_gateway_resource.notify_destination.id
  http_method      = "POST"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "notify_destination_integration" {
  rest_api_id             = aws_api_gateway_rest_api.api.id
  resource_id             = aws_api_gateway_resource.notify_destination.id
  http_method             = aws_api_gateway_method.notify_destination_post.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.notify.invoke_arn
}

# 前の許可（すべてのエンドポイント）を notify の許可に置き換える。新しい許可を作ってから前の許可を消すので、
# 入れ替えの間も /notify は止まらない。dev と prod の両方に反映されたら、この moved は消してよい
moved {
  from = aws_lambda_permission.api_gateway
  to   = aws_lambda_permission.api_gateway["notify"]
}

# 呼び出しを許可するエンドポイント。すべて（/*/*）にはしない。エンドポイントを Terraform から消しても、
# 新しいデプロイメントは古いリソースの削除より先に作られるので、次のデプロイメントまで公開され続ける。
# そのあいだも、ここにないエンドポイントからは Lambda が呼ばれない
resource "aws_lambda_permission" "api_gateway" {
  for_each = {
    notify = "POST/notify*" # /notify と /notify/{宛先名}
    docs   = "GET/docs"
    # webhook: webhook = "POST/webhook"
  }

  statement_id  = "AllowAPIGatewayInvoke-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.notify.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.api.execution_arn}/*/${each.value}"

  lifecycle {
    create_before_destroy = true
  }
}

# POST /webhook は、LINE のグループやユーザーの ID を調べるためのエンドポイント。今は使わず、API キーなしで
# 公開されるので、コメントアウトしている（Lambda の handle_webhook は残している）。
# 戻すときは、このファイルの「webhook:」の印がある行と、下のブロックのコメントを外す。
# 手順は docs/deployment.md の「LINE の送り先の ID を調べる」
#
# resource "aws_api_gateway_resource" "webhook" {
#   rest_api_id = aws_api_gateway_rest_api.api.id
#   parent_id   = aws_api_gateway_rest_api.api.root_resource_id
#   path_part   = "webhook"
# }
#
# # API Gateway Method: POST /webhook (APIキー不要 - LINEプラットフォームから送信される)
# resource "aws_api_gateway_method" "webhook_post" {
#   rest_api_id      = aws_api_gateway_rest_api.api.id
#   resource_id      = aws_api_gateway_resource.webhook.id
#   http_method      = "POST"
#   authorization    = "NONE"
#   api_key_required = false
# }
#
# resource "aws_api_gateway_integration" "webhook_integration" {
#   rest_api_id             = aws_api_gateway_rest_api.api.id
#   resource_id             = aws_api_gateway_resource.webhook.id
#   http_method             = aws_api_gateway_method.webhook_post.http_method
#   integration_http_method = "POST"
#   type                    = "AWS_PROXY"
#   uri                     = aws_lambda_function.notify.invoke_arn
# }

resource "aws_api_gateway_resource" "docs" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_rest_api.api.root_resource_id
  path_part   = "docs"
}

resource "aws_api_gateway_method" "docs_get" {
  rest_api_id      = aws_api_gateway_rest_api.api.id
  resource_id      = aws_api_gateway_resource.docs.id
  http_method      = "GET"
  authorization    = "NONE"
  api_key_required = false
}

resource "aws_api_gateway_integration" "docs_integration" {
  rest_api_id             = aws_api_gateway_rest_api.api.id
  resource_id             = aws_api_gateway_resource.docs.id
  http_method             = aws_api_gateway_method.docs_get.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.notify.invoke_arn
}

resource "aws_api_gateway_deployment" "deployment" {
  depends_on = [
    aws_api_gateway_integration.lambda_integration,
    aws_api_gateway_integration.notify_destination_integration,
    # webhook: aws_api_gateway_integration.webhook_integration,
    aws_api_gateway_integration.docs_integration,
  ]

  rest_api_id = aws_api_gateway_rest_api.api.id

  # NOTE: エンドポイント（resource / method / integration）を追加したら、このリストにも追加すること。
  # 追加しないと、その変更では再デプロイされない。
  # `.id` ではなくリソース全体を渡すのは、in-place更新（api_key_required の変更など）も検出するため。
  triggers = {
    redeployment = sha1(jsonencode([
      aws_api_gateway_resource.notify,
      aws_api_gateway_method.notify_post,
      aws_api_gateway_integration.lambda_integration,
      aws_api_gateway_resource.notify_destination,
      aws_api_gateway_method.notify_destination_post,
      aws_api_gateway_integration.notify_destination_integration,
      # webhook: aws_api_gateway_resource.webhook,
      # webhook: aws_api_gateway_method.webhook_post,
      # webhook: aws_api_gateway_integration.webhook_integration,
      aws_api_gateway_resource.docs,
      aws_api_gateway_method.docs_get,
      aws_api_gateway_integration.docs_integration,
    ]))
  }
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_api_gateway_stage" "prod" {
  deployment_id = aws_api_gateway_deployment.deployment.id
  rest_api_id   = aws_api_gateway_rest_api.api.id
  stage_name    = var.stage_name

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api_gateway_logs.arn
    format = jsonencode({
      requestId      = "$context.requestId"
      ip             = "$context.identity.sourceIp"
      httpMethod     = "$context.httpMethod"
      resourcePath   = "$context.resourcePath"
      status         = "$context.status"
      responseLength = "$context.responseLength"
      requestTime    = "$context.requestTime"
    })
  }
}

resource "aws_api_gateway_method_settings" "all" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  stage_name  = aws_api_gateway_stage.prod.stage_name
  method_path = "*/*"

  settings {
    logging_level      = "INFO"
    data_trace_enabled = false
    metrics_enabled    = true
  }
}

resource "aws_api_gateway_api_key" "api_key" {
  name    = "${local.name_prefix}-api-key"
  enabled = true
}

resource "aws_api_gateway_usage_plan" "usage_plan" {
  name = "${local.name_prefix}-usage-plan"

  api_stages {
    api_id = aws_api_gateway_rest_api.api.id
    stage  = aws_api_gateway_stage.prod.stage_name
  }
}

resource "aws_api_gateway_usage_plan_key" "usage_plan_key" {
  key_id        = aws_api_gateway_api_key.api_key.id
  key_type      = "API_KEY"
  usage_plan_id = aws_api_gateway_usage_plan.usage_plan.id
}
