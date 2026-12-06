module retryMessage {
  // メッセージの状態
  type Status = Pending | Processing | Completed

  // 現在のメッセージの状態
  var status: Status

  // 初期状態
  action init = {
    status' = Pending
  }

  // メッセージ送信開始
  action startProcessing = all {
    // Pendingのものしか送信できない
    status == Pending,
    status' = Processing,
  }

  action complete = all {
    status == Processing,
    status' = Completed,
  }

  // 状態遷移の定義
  action step = if ( status == Completed) {
    status' = Completed
  }else {
    any {
      startProcessing,
      complete,
    }
  }
}
