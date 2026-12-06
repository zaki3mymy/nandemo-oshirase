module retryMessage {
  // メッセージの状態
  type Status = Pending | Completed

  // 現在のメッセージの状態
  var status: Status

  // 初期状態
  action init = {
    status' = Pending
  }

  // メッセージ送信
  action send = all {
    // Pendingのものしか送信できない
    status == Pending,
    status' = Completed,
  }
}
