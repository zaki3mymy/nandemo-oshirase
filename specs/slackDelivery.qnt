// Slack への配信で、二重の投稿が決めた場合にしか起きないことを確かめる仕様。
//
// 対象は「1つの配信」（送り先とメッセージの内容・順番がすべて同じリクエストの集まり）。
// 同じ配信とみなす範囲は lineDelivery.qnt と同じ。
//
// Slack には LINE の再送キーにあたる仕組みがなく、同じ投稿を Slack の側では防げない。
// そのため、投稿できたと記録したメッセージだけを15分間は投稿せず、
// 結果が分からないメッセージは再送でもう一度投稿する（届くことを優先し、まれな二重投稿は許す）。
module slackDelivery {
  // --- 前提の大きさ。時間は実際の秒数ではなく、大小の関係だけを実装と合わせる ---

  // 実装の Lambda のタイムアウト（30秒）
  pure val LAMBDA_TIMEOUT = 1
  // 実装の SLACK_POSTING_TTL_SECONDS（35秒）。Lambda のタイムアウトより長い
  pure val POSTING_TTL = 2
  // 実装の RETRY_KEY_TTL_SECONDS（15分）
  pure val WINDOW = 3
  pure val MAX_TIME = 5

  pure val REQUESTS = Set(1, 2, 3)
  // 1つのリクエストは、1番のメッセージから順に投稿する
  pure val MESSAGES = Set(1, 2)
  pure val LAST_MESSAGE = 2

  // Busy は、ほかのリクエストが同じメッセージを投稿中のとき（503）
  type Result = Ok | Failed | Busy

  type Phase =
    | NotArrived
    // 「投稿中」と記録する前
    | Claiming
    | Posting
    // 投稿の結果を記録する前。値は、Slack から成功の応答を受け取ったか
    | Recording(bool)
    | Finished(Result)
    // Lambda の強制終了。呼び出し元は結果を受け取れない
    | Crashed

  type Request = { phase: Phase, message: int, startedAt: int }

  // DynamoDB の項目。値は期限の時刻。
  // 実装の「failed」はすぐに期限が切れて、項目がないのと同じ扱いになるので、NoRecord で表す
  type Record = NoRecord | PostingUntil(int) | PostedUntil(int)

  // 投稿できたと記録していないときは Unconfirmed、記録したときはその時刻
  type Confirmation = Unconfirmed | ConfirmedAt(int)

  // Slack に投稿されたメッセージ
  type Post = { request: int, at: int, confirmation: Confirmation }

  var now: int
  var requests: int -> Request
  var records: int -> Record
  var posts: int -> List[Post]

  // --- 補助 ---

  def isRunning(r: int): bool = match requests.get(r).phase {
    | Claiming => true
    | Posting => true
    | Recording(_) => true
    | _ => false
  }

  action setPhase(r: int, phase: Phase): bool =
    requests' = requests.setBy(r, old => { ...old, phase: phase })

  // メッセージを投稿し終えた。次があれば続け、なければ成功を返す
  action advance(r: int): bool = {
    val message = requests.get(r).message
    requests' = requests.setBy(r, old =>
      if (message == LAST_MESSAGE) { ...old, phase: Finished(Ok) }
      else { ...old, phase: Claiming, message: message + 1 })
  }

  action claim(r: int, message: int): bool = all {
    setPhase(r, Posting),
    records' = records.set(message, PostingUntil(now + POSTING_TTL)),
  }

  // --- 状態遷移 ---

  action init = all {
    now' = 0,
    requests' = REQUESTS.mapBy(_ => { phase: NotArrived, message: 1, startedAt: 0 }),
    records' = MESSAGES.mapBy(_ => NoRecord),
    posts' = MESSAGES.mapBy(_ => List()),
  }

  action arrive(r: int): bool = all {
    requests.get(r).phase == NotArrived,
    // リクエストに区別はないので、番号の順に届くことにして、調べる状態を減らす
    REQUESTS.forall(other => other < r implies requests.get(other).phase != NotArrived),
    requests' = requests.set(r, { phase: Claiming, message: 1, startedAt: now }),
    now' = now,
    records' = records,
    posts' = posts,
  }

  // 投稿の前に「投稿中」と記録する（条件付き書き込みなので、判定と書き込みは分かれない）
  action checkRecord(r: int): bool = {
    val message = requests.get(r).message
    all {
      requests.get(r).phase == Claiming,
      match records.get(message) {
        | NoRecord => claim(r, message)
        | PostingUntil(expiresAt) =>
            if (now < expiresAt) all { setPhase(r, Finished(Busy)), records' = records }
            else claim(r, message)
        | PostedUntil(expiresAt) =>
            if (now < expiresAt) all { advance(r), records' = records }
            else claim(r, message)
      },
      now' = now,
      posts' = posts,
    }
  }

  // 「投稿中」と記録できないときは、投稿せずに失敗を返す
  action checkRecordFails(r: int): bool = all {
    requests.get(r).phase == Claiming,
    setPhase(r, Finished(Failed)),
    now' = now,
    records' = records,
    posts' = posts,
  }

  // Slack に投稿された。confirmed が false のときは、応答が届かず結果が分からない
  action post(r: int, confirmed: bool): bool = all {
    requests.get(r).phase == Posting,
    setPhase(r, Recording(confirmed)),
    posts' = posts.setBy(requests.get(r).message, ps =>
      ps.append({ request: r, at: now, confirmation: Unconfirmed })),
    now' = now,
    records' = records,
  }

  // Slack に届かなかったか、Slack がエラーを返した（どちらも投稿されていない）
  action postRejected(r: int): bool = all {
    requests.get(r).phase == Posting,
    setPhase(r, Recording(false)),
    now' = now,
    records' = records,
    posts' = posts,
  }

  // 成功なら「投稿済み」と記録して次に進む。失敗なら記録を消し、すぐに再送できるようにする
  action recordResult(r: int): bool = {
    val message = requests.get(r).message
    all {
      match requests.get(r).phase {
        | Recording(confirmed) =>
            if (confirmed) all {
              advance(r),
              records' = records.set(message, PostedUntil(now + WINDOW)),
              posts' = posts.setBy(message, ps => ps.replaceAt(
                ps.length() - 1,
                { ...ps[ps.length() - 1], confirmation: ConfirmedAt(now) })),
            } else all {
              setPhase(r, Finished(Failed)),
              records' = records.set(message, NoRecord),
              posts' = posts,
            }
        | _ => all { false, requests' = requests, records' = records, posts' = posts }
      },
      now' = now,
    }
  }

  // 結果を記録できなくても、投稿の結果のとおりに進む（失敗として返すと、再送で二重に届くため）
  action recordResultFails(r: int): bool = all {
    match requests.get(r).phase {
      | Recording(confirmed) => if (confirmed) advance(r) else setPhase(r, Finished(Failed))
      | _ => all { false, requests' = requests }
    },
    now' = now,
    records' = records,
    posts' = posts,
  }

  action crash(r: int): bool = all {
    isRunning(r),
    setPhase(r, Crashed),
    now' = now,
    records' = records,
    posts' = posts,
  }

  // 時間を進める。タイムアウトに達した実行は、先に crash しないと時間が進まない
  action tick = all {
    now < MAX_TIME,
    REQUESTS.forall(r => isRunning(r) implies now < requests.get(r).startedAt + LAMBDA_TIMEOUT),
    now' = now + 1,
    requests' = requests,
    records' = records,
    posts' = posts,
  }

  // すべて終わった状態。検証で行き止まりと区別するために、そのまま留まる
  action stay = all {
    now == MAX_TIME,
    REQUESTS.forall(r => not(isRunning(r))),
    now' = now,
    requests' = requests,
    records' = records,
    posts' = posts,
  }

  action step = {
    nondet r = REQUESTS.oneOf()
    nondet confirmed = Set(true, false).oneOf()
    any {
      arrive(r),
      checkRecord(r),
      checkRecordFails(r),
      post(r, confirmed),
      postRejected(r),
      recordResult(r),
      recordResultFails(r),
      crash(r),
      tick,
      stay,
    }
  }

  // --- 守る性質 ---

  // 投稿できたと記録したメッセージは、その時から15分の間、もう一度投稿されない。
  // つまり、15分以内の二重投稿は、前の投稿の結果が分からないか、記録できなかったときにしか起きない
  val noRepostAfterConfirmed = MESSAGES.forall(message => {
    val ps = posts.get(message)
    ps.indices().forall(i => ps.indices().forall(j =>
      i < j implies match ps[i].confirmation {
        | Unconfirmed => true
        | ConfirmedAt(t) => t + WINDOW <= ps[j].at
      }))
  })

  // 同じメッセージを、2つのリクエストが同時に投稿しない
  val noConcurrentPosting = REQUESTS.forall(r1 => REQUESTS.forall(r2 =>
    (r1 != r2 and requests.get(r1).phase == Posting and requests.get(r2).phase == Posting)
      implies requests.get(r1).message != requests.get(r2).message))

  // 1つのリクエストが、同じメッセージを2回投稿しない
  val atMostOncePerRequest = MESSAGES.forall(message => {
    val ps = posts.get(message)
    ps.indices().forall(i => ps.indices().forall(j =>
      i != j implies ps[i].request != ps[j].request))
  })

  // 投稿していないメッセージを「投稿済み」と記録しない（再送しても届かなくなるため）
  val postedMeansDelivered = MESSAGES.forall(message => match records.get(message) {
    | PostedUntil(_) => posts.get(message).length() > 0
    | _ => true
  })

  // 成功（200）を返したら、すべてのメッセージが届いている
  val okMeansDelivered = REQUESTS.forall(r =>
    requests.get(r).phase == Finished(Ok) implies
      MESSAGES.forall(message => posts.get(message).length() > 0))

  // 前のメッセージが届くまで、次のメッセージは届かない
  val deliveredInOrder = MESSAGES.forall(message =>
    (message > 1 and posts.get(message).length() > 0) implies
      posts.get(message - 1).length() > 0)

  val safety = and {
    noRepostAfterConfirmed,
    noConcurrentPosting,
    atMostOncePerRequest,
    postedMeansDelivered,
    okMeansDelivered,
    deliveredInOrder,
  }

  // --- 具体的な流れ ---

  def postCount(message: int): int = posts.get(message).length()

  action sendMessage(r: int): bool =
    checkRecord(r).then(post(r, true)).then(recordResult(r))

  // 途中で失敗したリクエストを再送すると、失敗したメッセージから届く
  run resendAfterPartialFailureTest =
    init
      .then(arrive(1)).then(sendMessage(1))
      .then(checkRecord(1)).then(postRejected(1)).then(recordResult(1))
      .expect(and { postCount(1) == 1, postCount(2) == 0 })
      .then(arrive(2)).then(checkRecord(2)).then(sendMessage(2))
      .expect(and {
        requests.get(2).phase == Finished(Ok),
        postCount(1) == 1,
        postCount(2) == 1,
      })

  // 投稿中に届いた同じリクエストは、投稿せずに 503 を返す
  run concurrentRequestIsBusyTest =
    init
      .then(arrive(1)).then(checkRecord(1))
      .then(arrive(2)).then(checkRecord(2))
      .expect(and { requests.get(2).phase == Finished(Busy), postCount(1) == 0 })

  // 応答が届かず結果が分からないときは、再送でもう一度投稿する（二重投稿を許す）
  run repostAfterUnknownResultTest =
    init
      .then(arrive(1)).then(checkRecord(1)).then(post(1, false)).then(recordResult(1))
      .then(arrive(2)).then(sendMessage(2))
      .expect(postCount(1) == 2)

  // 投稿のあとに強制終了したときは、「投稿中」の期限が切れるまで 503 を返し、切れたら投稿する
  run repostAfterCrashTest =
    init
      .then(arrive(1)).then(checkRecord(1)).then(post(1, true)).then(crash(1))
      .then(arrive(2)).then(checkRecord(2))
      .expect(requests.get(2).phase == Finished(Busy))
      .then(POSTING_TTL.reps(_ => tick))
      .then(arrive(3)).then(sendMessage(3))
      .expect(postCount(1) == 2)

  // 15分は投稿に成功した時から数え、過ぎたリクエストは別の配信として届く
  run windowStartsAtSuccessTest =
    init
      .then(arrive(1)).then(sendMessage(1)).then(crash(1))
      .then((WINDOW - 1).reps(_ => tick))
      .then(arrive(2)).then(checkRecord(2))
      .expect(and { requests.get(2).message == 2, postCount(1) == 1 })
      .then(crash(2)).then(tick)
      .then(arrive(3)).then(sendMessage(3))
      .expect(postCount(1) == 2)
}
