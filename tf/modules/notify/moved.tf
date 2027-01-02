# 前の許可（すべてのエンドポイント）を notify の許可に置き換える。新しい許可を作ってから前の許可を消すので、
# 入れ替えの間も /notify は止まらない。dev と prod の両方に反映されたら、この moved は消してよい
moved {
  from = aws_lambda_permission.api_gateway
  to   = aws_lambda_permission.api_gateway["notify"]
}
