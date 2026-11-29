import Foundation
import SQLite3
import Security
import SwiftUI

struct SyncCredentials: Codable {
  var server: URL
  var library: UUID
  var token: String

  var email: String? = nil
  static func load() throws -> Self? {
    guard let value = try SecureItem.load(account: "paired-library") else { return nil }
    return try JSONDecoder().decode(Self.self, from: value)
  }
  func save() throws {
    try SecureItem.save(JSONEncoder().encode(self), account: "paired-library")
  }

}

struct SyncedCard: Equatable {
  let id: Int64
  let position: Int
  let round: Int
}

/// Undo uses the existing per-card sync epoch to supersede an already uploaded grade.
struct GradeUndo {
  struct Change {
    let card: Int64
    let epoch: Int64
    let roundBefore: Int64
    let stageAfter: Int64
    let roundAfter: Int64
  }

  let id = UUID()
  let answer: Change
  var newlySeen: Change?
}

final class SyncDatabase {
  let folder: URL
  var db: OpaquePointer?
  var attached = false
  var catalog: URL { folder.appendingPathComponent("library.sqlite") }

  init(library: UUID) throws {
    folder = URL.applicationSupportDirectory.appending(
      path: "\(TimingProbe.cacheDirectory)/\(library.uuidString)", directoryHint: .isDirectory)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    guard sqlite3_open(folder.appendingPathComponent("progress.sqlite").path, &db) == SQLITE_OK
    else {
      sqlite3_close(db)
      db = nil
      throw PracticeError("Could not open saved progress.")
    }
    sqlite3_busy_timeout(db, 10000)
    try execute(
      "CREATE TABLE IF NOT EXISTS states(card INTEGER PRIMARY KEY, epoch INTEGER, stage INTEGER, round INTEGER, dirty INTEGER)"
    )
    try execute("CREATE INDEX IF NOT EXISTS dirty_cards ON states(card) WHERE dirty=1")
    try execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT)")
    if FileManager.default.fileExists(atPath: catalog.path) { try attach() }
  }

  deinit { sqlite3_close(db) }
  func failure() -> PracticeError { PracticeError(String(cString: sqlite3_errmsg(db))) }
  let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

  func query<T>(
    _ sql: String, _ values: [Int64] = [], strings: [String] = [], read: (OpaquePointer) -> T
  ) throws -> [T] {
    var ptr: OpaquePointer?
    guard sqlite3_prepare_v2(db, sql, -1, &ptr, nil) == SQLITE_OK, let ptr else { throw failure() }
    defer { sqlite3_finalize(ptr) }
    for (i, n) in values.enumerated() { sqlite3_bind_int64(ptr, Int32(i + 1), n) }
    for (i, s) in strings.enumerated() {
      sqlite3_bind_text(ptr, Int32(values.count + i + 1), s, -1, transient)
    }
    var output: [T] = []
    while true {
      switch sqlite3_step(ptr) {
      case SQLITE_ROW: output.append(read(ptr))
      case SQLITE_DONE: return output
      default: throw failure()
      }
    }
  }

  func execute(_ sql: String, _ values: [Int64] = [], strings: [String] = []) throws {
    _ = try query(sql, values, strings: strings) { _ in () }
  }

  func transaction(_ body: () throws -> Void) throws {
    try execute("BEGIN IMMEDIATE")
    do {
      try body()
      try execute("COMMIT")
    } catch {
      try? execute("ROLLBACK")
      throw error
    }
  }

  func meta(_ key: String) throws -> String {
    try query("SELECT value FROM metadata WHERE key=?", strings: [key]) {
      String(cString: sqlite3_column_text($0, 0))
    }.first ?? ""
  }

  func setMeta(_ key: String, _ value: String) throws {
    try execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", strings: [key, value])
  }

  func attach() throws {
    try execute("ATTACH DATABASE ? AS catalog", strings: [catalog.path])
    attached = true
  }

  func entries(library: UUID) throws -> [(DeckEntry, PracticeCounts)] {
    if incremental { return try cachedEntries(library: library) }
    guard attached else { return [] }
    return try query(
      """
      SELECT d.id,d.name,count(m.card),sum(CASE WHEN m.card IS NOT NULL AND coalesce(s.stage,0)=0 THEN 1 ELSE 0 END),
             count(*) FILTER (WHERE s.stage=1),count(*) FILTER (WHERE s.stage=2)
      FROM catalog.decks d LEFT JOIN catalog.members m ON m.deck=d.id LEFT JOIN states s ON s.card=m.card
      GROUP BY d.id ORDER BY d.name COLLATE NOCASE
      """
    ) { row in
      let entry = DeckEntry(
        url: catalog, title: String(cString: sqlite3_column_text(row, 1)), exportID: library,
        count: Int(sqlite3_column_int64(row, 2)), scope: sqlite3_column_int64(row, 0))
      return (
        entry,
        PracticeCounts(
          new: Int(sqlite3_column_int64(row, 3)), learning: Int(sqlite3_column_int64(row, 4)),
          done: Int(sqlite3_column_int64(row, 5)))
      )
    }
  }

  func counts(_ deck: Int64) throws -> PracticeCounts {
    try query(
      """
      SELECT count(*) FILTER (WHERE coalesce(stage,0)=0),count(*) FILTER (WHERE stage=1),count(*) FILTER (WHERE stage=2)
      FROM \(incremental ? "catalog.listing" : "catalog.members") m LEFT JOIN states s ON m.card=s.card WHERE deck=?
      """, [deck]
    ) { row in
      PracticeCounts(
        new: Int(sqlite3_column_int64(row, 0)), learning: Int(sqlite3_column_int64(row, 1)),
        done: Int(sqlite3_column_int64(row, 2)))
    }[0]
  }

  func next(_ deck: Int64) throws -> SyncedCard? {
    if incremental {
      return try query(
        """
        SELECT m.card,CASE WHEN b.version>=m.version THEN b.pos ELSE -1 END,coalesce(s.round,1) AS visit
        FROM catalog.listing m LEFT JOIN states s ON s.card=m.card LEFT JOIN catalog.bodies b ON b.id=m.card
        WHERE m.deck=? AND coalesce(s.stage,0)<2 ORDER BY visit,m.rank LIMIT 1
        """, [deck]
      ) { r in
        SyncedCard(
          id: sqlite3_column_int64(r, 0), position: Int(sqlite3_column_int64(r, 1)),
          round: Int(sqlite3_column_int64(r, 2)))
      }.first
    }
    return try query(
      """
      SELECT m.card,m.position,coalesce(s.round,1) AS visit FROM catalog.members m LEFT JOIN states s ON m.card=s.card
      WHERE m.deck=? AND coalesce(s.stage,0)<2 ORDER BY visit,m.position LIMIT 1
      """, [deck]
    ) { row in
      SyncedCard(
        id: sqlite3_column_int64(row, 0), position: Int(sqlite3_column_int64(row, 1)),
        round: Int(sqlite3_column_int64(row, 2)))
    }.first
  }

  @discardableResult
  func seen(_ card: SyncedCard) throws -> GradeUndo.Change? {
    try query(
      """
      INSERT INTO states VALUES(?,0,1,1,1) ON CONFLICT(card) DO UPDATE SET stage=1,dirty=1 WHERE stage=0
      RETURNING epoch,round
      """, [card.id]
    ) { row in
      let round = sqlite3_column_int64(row, 1)
      return GradeUndo.Change(card: card.id, epoch: sqlite3_column_int64(row, 0),
                              roundBefore: round, stageAfter: 1, roundAfter: round)
    }.first
  }
  func grade(_ card: SyncedCard, right: Bool) throws -> GradeUndo? {
    let round = Int64(card.round)
    let stage: Int64 = right ? 2 : 1
    let nextRound = right ? round : round + 1
    return try query(
      "UPDATE states SET stage=?,round=?,dirty=1 WHERE card=? AND stage=1 AND round=? RETURNING epoch",
      [stage, nextRound, card.id, round]
    ) { row in
      GradeUndo(answer: .init(card: card.id, epoch: sqlite3_column_int64(row, 0),
                             roundBefore: round, stageAfter: stage, roundAfter: nextRound))
    }.first
  }
  func undo(_ grade: GradeUndo) throws -> Bool {
    func restore(_ change: GradeUndo.Change, to stage: Int64) throws -> Bool {
      try execute(
        """
        UPDATE states SET epoch=epoch+1,stage=?,round=?,dirty=1
        WHERE card=? AND epoch=? AND stage=? AND round=?
        """, [stage, change.roundBefore, change.card, change.epoch, change.stageAfter, change.roundAfter])
      return sqlite3_changes(db) == 1
    }
    var restored = false
    try transaction {
      restored = try restore(grade.answer, to: 1)
      if restored, let reveal = grade.newlySeen {
        _ = try restore(reveal, to: 0)
      }
    }
    return restored
  }
  func restart(_ deck: Int64) throws {
    try execute(
      "UPDATE states SET epoch=epoch+1,stage=0,round=1,dirty=1 WHERE card IN (SELECT card FROM \(incremental ? "catalog.listing" : "catalog.members") WHERE deck=?)",
      [deck])
  }
  // Old offline exports did not contain Anki card IDs. Only adopt one when
  // its name, card order and both rendered sides match the synced deck.
  func adopt(_ entry: DeckEntry) throws -> Bool {
    guard attached else { return false }
    if incremental {
      guard
        let id = try query(
          "SELECT id FROM catalog.deck_info WHERE name=? AND loaded=version",
          strings: [entry.title], read: { sqlite3_column_int64($0, 0) }
        ).first
      else { return false }
      guard try missing(id, limit: 1).isEmpty else { return false }
    }
    let key = "import-" + entry.exportID.uuidString
    let previous = try meta(key)
    if previous == "adopted" { return true }
    let revision = incremental ? try meta("v2-base") + ":" + meta("v2-seq") : try meta("revision")
    if previous == revision { return false }
    guard
      let scope = try query(
        "SELECT id FROM \(incremental ? "catalog.deck_info" : "catalog.decks") WHERE name=?",
        strings: [entry.title],
        read: { sqlite3_column_int64($0, 0) }
      ).first
    else {
      try setMeta(key, revision)
      return false
    }
    try execute("ATTACH DATABASE ? AS legacy", strings: [entry.url.path])
    defer { try? execute("DETACH DATABASE legacy") }
    let ids = try query(
      """
      WITH ordered AS (
          \(incremental ? "SELECT b.pos AS position,m.card,row_number() OVER (ORDER BY m.rank)-1 AS legacy_pos FROM catalog.listing m JOIN catalog.bodies b ON b.id=m.card WHERE m.deck=?" : "SELECT position,card,row_number() OVER (ORDER BY position)-1 AS legacy_pos FROM catalog.members WHERE deck=?")
      )
      SELECT o.card FROM ordered o
      JOIN catalog.cards c ON c.position=o.position
      JOIN legacy.cards l ON l.position=o.legacy_pos
      WHERE l.question=c.question AND l.answer=c.answer AND l.ordinal=c.ordinal
      ORDER BY o.position
      """, [scope]
    ) { sqlite3_column_int64($0, 0) }
    guard ids.count == entry.count, try counts(scope).total == entry.count else {
      try setMeta(key, revision)
      return false
    }
    let checkpoint = try Checkpoint(for: entry)
    try transaction {
      if FileManager.default.fileExists(atPath: checkpoint.url.path) {
        let pass = try checkpoint.load(count: entry.count)
        let misses = Set(pass.misses)
        let pending = Set(pass.cards.dropFirst(pass.index))
        for (index, cid) in ids.enumerated() {
          let stage: Int64
          var round = Int64(pass.number)
          if misses.contains(index) {
            stage = 1
            round += 1
          } else if pending.contains(index) {
            if pass.number == 1 && !(pass.currentShown == true && pass.cards[pass.index] == index) {
              continue
            }
            stage = 1
          } else {
            stage = 2
          }
          try execute(
            """
            INSERT INTO states VALUES(?,0,?,?,1) ON CONFLICT(card) DO UPDATE SET
            stage=max(stage,excluded.stage),round=max(round,excluded.round),dirty=1
            WHERE epoch=0 AND (excluded.stage>stage OR excluded.round>round)
            """, [cid, stage, round])
        }
      }
      try setMeta(key, "adopted")
    }
    return true
  }
  func outgoing() throws -> [[Int64]] {
    try query("SELECT card,epoch,stage,round FROM states WHERE dirty=1 ORDER BY card LIMIT 1000") {
      r in (0..<4).map { sqlite3_column_int64(r, $0) }
    }
  }
  @discardableResult
  func mergeRows(_ rows: [[Int64]]) throws -> Bool {
    var changed = false
    for row in rows {
      guard row.count == 4, row[0] > 0, row[1] >= 0, (0...2).contains(row[2]), row[3] >= 1 else {
        throw PracticeError("Invalid progress from the server.")
      }
      try execute(
        """
        INSERT INTO states VALUES(?,?,?,?,0) ON CONFLICT(card) DO UPDATE SET
          epoch=excluded.epoch,
          stage=CASE WHEN excluded.epoch>epoch THEN excluded.stage ELSE max(stage,excluded.stage) END,
          round=CASE WHEN excluded.epoch>epoch THEN excluded.round ELSE max(round,excluded.round) END
        WHERE excluded.epoch>epoch OR (excluded.epoch=epoch AND (excluded.stage>stage OR excluded.round>round))
        """, row)
      if sqlite3_changes(db) > 0 { changed = true }
    }
    return changed
  }
  func merge(_ page: ProgressPage, sent: [[Int64]]) throws -> Bool {
    var changed = false
    try transaction {
      for row in sent {
        try execute(
          "UPDATE states SET dirty=0 WHERE card=? AND epoch=? AND stage=? AND round=?", row)
      }
      changed = try mergeRows(page.rows)
      try setMeta("cursor", String(page.cursor))
    }
    return changed
  }
}

struct ProgressPage: Decodable {
  let rows: [[Int64]]
  let cursor: Int64
  let more: Bool
}
private struct AccountSession: Decodable {
  let email: String?
  let library: UUID
  let token: String
}
private struct ProgressUpload: Encodable {
  let rows: [[Int64]]
  let cursor: Int64
}

private final class NoRedirect: NSObject, URLSessionTaskDelegate {
  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse,
    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void
  ) {
    completionHandler(nil)
  }
}

@MainActor
final class SyncStore: ObservableObject {
  static let defaultServer = "https://donkie-sync.tail75af56.ts.net"
  @Published var credentials: SyncCredentials?
  @Published var entries: [DeckEntry] = []
  @Published var counts: [Int64: PracticeCounts] = [:]
  @Published var catalogChange = 0
  @Published var change = 0
  @Published var status = ""
  @Published var busy = false
  var database: SyncDatabase?
  var offlineTask: Task<Void, Never>?
  var prefetchTask: Task<Void, Never>?
  var assetTasks: [String: Task<Data, Error>] = [:]
  private var delayed: Task<Void, Never>?
  let session: URLSession
  init() {
    let config = URLSessionConfiguration.ephemeral
    #if DEBUG && targetEnvironment(simulator)
      if TimingProbe.offline { config.protocolClasses = [OfflineProbe.self] }
    #endif
    config.timeoutIntervalForRequest = 60
    config.timeoutIntervalForResource = 3600
    session = URLSession(configuration: config, delegate: NoRedirect(), delegateQueue: nil)
    do {
      credentials = try SyncCredentials.load()
      if let credentials {
        database = try SyncDatabase(library: credentials.library)
        try refresh()
      }
    } catch { status = error.localizedDescription }
  }

  func refresh() throws {
    guard let credentials, let database else { return }
    let items = try database.entries(library: credentials.library)
    entries = items.map(\.0)
    counts = Dictionary(
      uniqueKeysWithValues: items.compactMap { entry, c in entry.scope.map { ($0, c) } })
  }

  func request(_ server: URL, _ endpoint: String, token: String? = nil, data: Data? = nil)
    -> URLRequest
  {
    var req = URLRequest(url: server.appending(path: endpoint))
    if let token { req.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
    if let data {
      req.httpMethod = "POST"
      req.httpBody = data
      req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    }
    return req
  }
  func check(_ response: URLResponse) throws -> HTTPURLResponse {
    guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
      throw PracticeError(
        "Sync request failed (\((response as? HTTPURLResponse)?.statusCode ?? 0)).")
    }
    return http
  }
  func completeSignIn(_ url: URL) async throws {
    let proof = try GoogleLogin.finish(url)
    let server = URL(string: Self.defaultServer)!
    let (data, response) = try await session.data(
      for: request(server, "v1/auth/exchange", data: try JSONEncoder().encode(proof)))
    _ = try check(response)
    let reply = try JSONDecoder().decode(AccountSession.self, from: data)
    guard let email = reply.email else {
      throw PracticeError("Google sign-in did not return an account.")
    }
    if let previous = credentials, previous.library != reply.library, let database,
      try !database.outgoing().isEmpty
    {
      throw PracticeError("Sync your current account’s pending grades before switching accounts.")
    }
    let value = SyncCredentials(
      server: server, library: reply.library, token: reply.token, email: email)
    let store = try SyncDatabase(library: value.library)
    let previous = credentials
    try value.save()
    credentials = value
    database = store
    entries = []
    counts = [:]
    status = "Syncing…"
    change += 1
    catalogChange += 1
    try refresh()
    try? SecureItem.remove(account: "google-login")
    if let previous { try? await revoke(previous) }
    await sync()
  }
  private func revoke(_ value: SyncCredentials) async throws {
    let (_, response) = try await session.data(
      for: request(value.server, "v1/auth/logout", token: value.token, data: Data("{}".utf8)))
    if (response as? HTTPURLResponse)?.statusCode != 401 { _ = try check(response) }
  }
  func signOut() async throws {
    guard let value = credentials else { return }
    try await revoke(value)
    try SecureItem.remove(account: "paired-library")
    try? SecureItem.remove(account: "google-login")
    credentials = nil
    database = nil
    entries = []
    counts = [:]
    status = ""
    catalogChange += 1
    change += 1
  }
  func schedule() {
    delayed?.cancel()
    delayed = Task {
      try? await Task.sleep(for: .seconds(1))
      if !Task.isCancelled { await sync() }
    }
  }
  func sync() async {
    guard !busy, let credentials, let store = database else { return }
    busy = true
    defer {
      busy = false
      if self.credentials?.token != credentials.token, self.credentials != nil { schedule() }
    }
    do {
      func syncIndex() async throws {
        let idx: DeckIndex = try await fetch(
          "v2/index",
          [
            "base": try store.meta("v2-base"),
            "seq": Int64(try store.meta("v2-seq")) ?? -1,
            "clock": Int64(try store.meta("v2-clock")) ?? -1,
          ], using: credentials)
        guard self.credentials?.token == credentials.token else { return }
        let contentChanged =
          (try store.meta("v2-base")) != idx.base || (try? store.meta("v2-seq")) != String(idx.seq)
        if !idx.base.isEmpty, try store.installIndex(idx, library: credentials.library) {
          if contentChanged { catalogChange += 1 }
          change += 1
          try refresh()
        }
        status = idx.base.isEmpty ? "Waiting for your Mac to sync its decks." : "Up to date"
      }
      if !store.incremental { try await syncIndex() }
      var changed = false
      repeat {
        let batch = TimingProbe.enabled ? [] : try store.outgoing()
        let upload = try ProgressUpload(rows: batch, cursor: Int64(store.meta("cursor")) ?? 0)
        let req = request(
          credentials.server, "v1/progress", token: credentials.token,
          data: try JSONEncoder().encode(upload))
        let (data, response) = try await session.data(for: req)
        guard self.credentials?.token == credentials.token else { return }
        _ = try check(response)
        let page = try JSONDecoder().decode(ProgressPage.self, from: data)
        if try store.merge(page, sent: batch) { changed = true }
        if !page.more && batch.count < 1000 { break }
      } while true
      if changed {
        change += 1
        try refresh()
      }
      try await syncIndex()
    } catch {
      if self.credentials?.token == credentials.token {
        status = "Sync pending. " + error.localizedDescription
      }
    }
  }
}
