// LINE への配信で、同じ配信が二重に届かないことを確かめる仕様。
//
// 対象は「1つの配信」（送り先とメッセージの内容・順番がすべて同じリクエストの集まり）。
// リクエスト元は区別しないので、クライアントの再送も、別のシステムからの同じリクエストも、
// 定時お知らせの自動リトライも、同じ配信への別のリクエストとして表す。
// 内容か送り先が違う配信は再送キーを共有しないので、互いに影響しない。dry run は送信しない。
module lineDelivery {
  // --- 前提の大きさ。時間は実際の秒数ではなく、大小の関係だけを実装と合わせる ---

  // 実装の Lambda のタイムアウト（30秒）
  pure val LAMBDA_TIMEOUT = 1
  // 実装の RETRY_KEY_TTL_SECONDS（15分）
  pure val WINDOW = 3
  // LINE が再送キーを覚えている時間（最初のリクエストから24時間）
  pure val LINE_KEY_VALIDITY = 6
  pure val MAX_TIME = 5

  pure val REQUESTS = Set(1, 2, 3)
  // 5件ずつのまとまり。1つのリクエストは、1番から順に送る
  pure val BATCHES = Set(1, 2)
  pure val LAST_BATCH = 2

  // createdAt は、そのまとまりを最初に送ろうとした時刻。15分はここから数える
  type RetryKey = { id: int, createdAt: int }

  type Result = Ok | Failed

  type Phase =
    | NotArrived
    | GettingKey
    | Pushing(RetryKey)
    | Finished(Result)
    // Lambda の強制終了。呼び出し元は結果を受け取れない
    | Crashed

  type Request = { phase: Phase, batch: int, startedAt: int }

  // DynamoDB の項目
  type KeyRecord = NoKey | Key(RetryKey)

  var now: int
  var requests: int -> Request
  var records: int -> KeyRecord
  var nextKeyId: int
  // LINE が受け付けた再送キーと、その時刻
  var accepted: int -> int
  // まとまりごとに、利用者に届いた回数だけ、使った再送キーを並べたもの
  var delivered: int -> List[RetryKey]

  // --- 補助 ---

  def isRunning(r: int): bool = match requests.get(r).phase {
    | GettingKey => true
    | Pushing(_) => true
    | _ => false
  }

  def isKnownToLine(key: RetryKey): bool = and {
    accepted.keys().contains(key.id),
    now < accepted.get(key.id) + LINE_KEY_VALIDITY,
  }

  action setPhase(r: int, phase: Phase): bool =
    requests' = requests.setBy(r, old => { ...old, phase: phase })

  // まとまりを送り終えた。次があれば続け、なければ成功を返す
  action advance(r: int): bool = {
    val batch = requests.get(r).batch
    requests' = requests.setBy(r, old =>
      if (batch == LAST_BATCH) { ...old, phase: Finished(Ok) }
      else { ...old, phase: GettingKey, batch: batch + 1 })
  }

  action acceptByLine(batch: int, key: RetryKey): bool = all {
    accepted' = accepted.put(key.id, now),
    delivered' = delivered.setBy(batch, used => used.append(key)),
  }

  action reuseKey(r: int, key: RetryKey): bool = all {
    setPhase(r, Pushing(key)),
    records' = records,
    nextKeyId' = nextKeyId,
  }

  action storeKey(r: int, batch: int, key: RetryKey): bool = all {
    setPhase(r, Pushing(key)),
    records' = records.set(batch, Key(key)),
    nextKeyId' = nextKeyId + 1,
  }

  action keepLine = all {
    accepted' = accepted,
    delivered' = delivered,
  }

  // --- 状態遷移 ---

  action init = all {
    now' = 0,
    requests' = REQUESTS.mapBy(_ => { phase: NotArrived, batch: 1, startedAt: 0 }),
    records' = BATCHES.mapBy(_ => NoKey),
    nextKeyId' = 1,
    accepted' = Map(),
    delivered' = BATCHES.mapBy(_ => List()),
  }

  action arrive(r: int): bool = all {
    requests.get(r).phase == NotArrived,
    // リクエストに区別はないので、番号の順に届くことにして、調べる状態を減らす
    REQUESTS.forall(other => other < r implies requests.get(other).phase != NotArrived),
    requests' = requests.set(r, { phase: GettingKey, batch: 1, startedAt: now }),
    now' = now,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  // 有効な再送キーがあれば使い、なければ作る（条件付き書き込みなので、判定と書き込みは分かれない）
  action getKey(r: int): bool = {
    val batch = requests.get(r).batch
    val newKey = { id: nextKeyId, createdAt: now }
    all {
      requests.get(r).phase == GettingKey,
      match records.get(batch) {
        | Key(key) =>
            if (now < key.createdAt + WINDOW) reuseKey(r, key) else storeKey(r, batch, newKey)
        | NoKey => storeKey(r, batch, newKey)
      },
      now' = now,
      keepLine,
    }
  }

  // 再送キーを記録できないときは、送らずに失敗を返す
  action getKeyFails(r: int): bool = all {
    requests.get(r).phase == GettingKey,
    setPhase(r, Finished(Failed)),
    now' = now,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  // LINE がリクエストを受け取った。confirmed が false のときは、応答が届かず結果が分からない
  action push(r: int, confirmed: bool): bool = {
    val batch = requests.get(r).batch
    all {
      match requests.get(r).phase {
        | Pushing(key) => all {
            if (isKnownToLine(key)) keepLine // 409
            else acceptByLine(batch, key),
            if (confirmed) advance(r) else setPhase(r, Finished(Failed)),
          }
        | _ => all { false, keepLine, requests' = requests }
      },
      now' = now,
      records' = records,
      nextKeyId' = nextKeyId,
    }
  }

  // LINE に届かなかったか、LINE がエラーを返した（どちらも送信されていない）
  action pushRejected(r: int): bool = all {
    match requests.get(r).phase {
      | Pushing(_) => true
      | _ => false
    },
    setPhase(r, Finished(Failed)),
    now' = now,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  action crash(r: int): bool = all {
    isRunning(r),
    setPhase(r, Crashed),
    now' = now,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  // 時間を進める。タイムアウトに達した実行は、先に crash しないと時間が進まない
  action tick = all {
    now < MAX_TIME,
    REQUESTS.forall(r => isRunning(r) implies now < requests.get(r).startedAt + LAMBDA_TIMEOUT),
    now' = now + 1,
    requests' = requests,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  // すべて終わった状態。検証で行き止まりと区別するために、そのまま留まる
  action stay = all {
    now == MAX_TIME,
    REQUESTS.forall(r => not(isRunning(r))),
    now' = now,
    requests' = requests,
    records' = records,
    nextKeyId' = nextKeyId,
    keepLine,
  }

  action step = {
    nondet r = REQUESTS.oneOf()
    nondet confirmed = Set(true, false).oneOf()
    any {
      arrive(r),
      getKey(r),
      getKeyFails(r),
      push(r, confirmed),
      pushRejected(r),
      crash(r),
      tick,
      stay,
    }
  }

  // --- 守る性質 ---

  // 最初に送ろうとした時から15分の間に、同じまとまりは1回しか届かない
  val atMostOncePerWindow = BATCHES.forall(batch => {
    val used = delivered.get(batch)
    used.indices().forall(i => used.indices().forall(j => or {
      i == j,
      used[i].createdAt + WINDOW <= used[j].createdAt,
      used[j].createdAt + WINDOW <= used[i].createdAt,
    }))
  })

  // 成功（200）を返したら、すべてのまとまりが届いている
  val okMeansDelivered = REQUESTS.forall(r =>
    requests.get(r).phase == Finished(Ok) implies
      BATCHES.forall(batch => delivered.get(batch).length() > 0))

  // 前のまとまりが届くまで、次のまとまりは届かない
  val deliveredInOrder = BATCHES.forall(batch =>
    (batch > 1 and delivered.get(batch).length() > 0) implies
      delivered.get(batch - 1).length() > 0)

  val safety = and {
    atMostOncePerWindow,
    okMeansDelivered,
    deliveredInOrder,
  }

  // --- 具体的な流れ ---

  def deliveredCount(batch: int): int = delivered.get(batch).length()

  action sendBatch(r: int): bool = getKey(r).then(push(r, true))

  // 応答が届かず結果が分からないまま再送しても、二重に届かない
  run resendAfterUnknownResultTest =
    init
      .then(arrive(1)).then(getKey(1)).then(push(1, false))
      .then(arrive(2)).then(sendBatch(2)).then(sendBatch(2))
      .expect(and {
        requests.get(1).phase == Finished(Failed),
        requests.get(2).phase == Finished(Ok),
        deliveredCount(1) == 1,
        deliveredCount(2) == 1,
      })

  // 途中で失敗したリクエストを再送すると、失敗したまとまりから届く
  run resendAfterPartialFailureTest =
    init
      .then(arrive(1)).then(sendBatch(1)).then(getKey(1)).then(pushRejected(1))
      .expect(and { deliveredCount(1) == 1, deliveredCount(2) == 0 })
      .then(arrive(2)).then(sendBatch(2)).then(sendBatch(2))
      .expect(and {
        requests.get(2).phase == Finished(Ok),
        deliveredCount(1) == 1,
        deliveredCount(2) == 1,
      })

  // 同時に届いた同じリクエストは、どちらも成功を返し、1回だけ届く
  run concurrentRequestsTest =
    init
      .then(arrive(1)).then(arrive(2))
      .then(getKey(1)).then(getKey(2)).then(push(2, true)).then(push(1, true))
      .then(getKey(1)).then(getKey(2)).then(push(1, true)).then(push(2, true))
      .expect(and {
        requests.get(1).phase == Finished(Ok),
        requests.get(2).phase == Finished(Ok),
        deliveredCount(1) == 1,
        deliveredCount(2) == 1,
      })

  // 15分は最初に送ろうとした時から数え、再送しても延びない。
  // 直前の再送で届いていても、15分を過ぎたリクエストは別の配信として届く（許容している）
  run windowStartsAtFirstAttemptTest =
    init
      .then(arrive(1)).then(getKey(1)).then(pushRejected(1))
      .then((WINDOW - 1).reps(_ => tick))
      .then(arrive(2)).then(sendBatch(2))
      .then(crash(2))
      .then(tick)
      .then(arrive(3)).then(sendBatch(3))
      .expect(deliveredCount(1) == 2)
}
