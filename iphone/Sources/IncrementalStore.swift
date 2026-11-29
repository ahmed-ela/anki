import Foundation
import SQLite3

private func textColumn(_ stmt: OpaquePointer, _ i: Int32) -> String {
  String(cString: sqlite3_column_text(stmt, i))
}

struct CloudDeck: Decodable {
  let id: Int64, name: String, version: Int64, total: Int64, learning: Int64, done: Int64
  init(from decoder: Decoder) throws {
    var row = try decoder.unkeyedContainer()
    id = try row.decode(Int64.self)
    name = try row.decode(String.self)
    version = try row.decode(Int64.self)
    total = try row.decode(Int64.self)
    learning = try row.decode(Int64.self)
    done = try row.decode(Int64.self)
  }
}
struct CloudCard: Decodable {
  let id: Int64, version: Int64, ordinal: Int64, question: String, answer: String
  init(from decoder: Decoder) throws {
    var row = try decoder.unkeyedContainer()
    id = try row.decode(Int64.self)
    version = try row.decode(Int64.self)
    ordinal = try row.decode(Int64.self)
    question = try row.decode(String.self)
    answer = try row.decode(String.self)
  }
}
struct DeckIndex: Decodable {
  let base: String, seq: Int64, clock: Int64, decks: [CloudDeck], deleted: [Int64], assets: [String]
}
struct DeckWindow: Decodable {
  let base: String, seq: Int64, version: Int64, members: [[Int64]], states: [[Int64]]?,
    cards: [CloudCard]
}
struct CardWindow: Decodable {
  let base: String, seq: Int64, cards: [CloudCard]
}
struct MediaList: Decodable { let names: [String] }

extension SyncDatabase {
  var incremental: Bool { (try? meta("v2-ready")) == "1" }

  func prepareCache(library: UUID, base: String) throws {
    if try query("SELECT 1 FROM catalog.sqlite_master WHERE name='deck'", read: { _ in true })
      .isEmpty
    {
      try execute("PRAGMA catalog.application_id=1095782987")
      try execute("PRAGMA catalog.user_version=1")
      try execute("CREATE TABLE catalog.deck(name TEXT,id TEXT)")
      try execute("INSERT INTO catalog.deck VALUES('donkie',?)", strings: [library.uuidString])
      try execute(
        "CREATE TABLE catalog.cards(position INTEGER PRIMARY KEY,ordinal INTEGER,question TEXT,answer TEXT)"
      )
      try execute("CREATE TABLE catalog.media(name TEXT PRIMARY KEY,data BLOB)")
    }
    try execute(
      "CREATE TABLE IF NOT EXISTS catalog.deck_info(id INTEGER PRIMARY KEY,name TEXT,version INTEGER,total INTEGER,learning INTEGER,done INTEGER,loaded INTEGER)"
    )
    try execute(
      "CREATE TABLE IF NOT EXISTS catalog.listing(deck INTEGER,rank INTEGER,card INTEGER,version INTEGER,PRIMARY KEY(deck,rank)) WITHOUT ROWID"
    )
    try execute("CREATE INDEX IF NOT EXISTS catalog.listed_cards ON listing(card,deck)")
    try execute(
      "CREATE TABLE IF NOT EXISTS catalog.bodies(id INTEGER PRIMARY KEY,pos INTEGER UNIQUE,version INTEGER)"
    )
    // Build 4 already has these card bodies, membership and assets on disk.
    if !incremental, try meta("revision") == base, !base.isEmpty,
      try !query("SELECT 1 FROM catalog.sqlite_master WHERE name='members'", read: { _ in true })
        .isEmpty
    {
      try execute(
        "INSERT OR IGNORE INTO catalog.bodies SELECT card,min(position),0 FROM catalog.members GROUP BY card"
      )
      try execute(
        "INSERT OR IGNORE INTO catalog.listing SELECT deck,position,card,0 FROM catalog.members")
      try execute(
        "INSERT OR IGNORE INTO catalog.deck_info SELECT id,name,0,0,0,0,0 FROM catalog.decks")
    } else if try meta("v2-base") != base {
      for table in ["deck_info", "listing", "bodies", "cards", "media"] {
        try execute("DELETE FROM catalog." + table)
      }
    }
    try setMeta("v2-ready", "1")
    try setMeta("v2-base", base)
  }

  func installIndex(_ index: DeckIndex, library: UUID) throws -> Bool {
    let fresh = !incremental || (try? meta("v2-base")) != index.base
    if !fresh && index.decks.isEmpty && index.deleted.isEmpty && index.assets.isEmpty
      && (try? meta("v2-clock")) == String(index.clock)
      && (try? meta("v2-seq")) == String(index.seq)
    {
      return false
    }
    if !attached { try attach() }
    try transaction {
      if fresh { try prepareCache(library: library, base: index.base) }
      for d in index.decks {
        try execute(
          """
          INSERT INTO catalog.deck_info(id,version,total,learning,done,name,loaded) VALUES(?,?,?,?,?,?,-1)
          ON CONFLICT(id) DO UPDATE SET name=excluded.name,version=excluded.version,total=excluded.total,learning=excluded.learning,done=excluded.done
          """, [d.id, d.version, d.total, d.learning, d.done], strings: [d.name])
      }
      for id in index.deleted {
        try execute("DELETE FROM catalog.deck_info WHERE id=?", [id])
        try execute("DELETE FROM catalog.listing WHERE deck=?", [id])
      }
      for name in index.assets {
        try execute("DELETE FROM catalog.media WHERE name=?", strings: [name])
      }
      try setMeta("v2-seq", String(index.seq))
      try setMeta("v2-clock", String(index.clock))
    }
    return true
  }

  func cachedEntries(library: UUID) throws -> [(DeckEntry, PracticeCounts)] {
    try query(
      """
      WITH grades AS (SELECT m.deck,count(*) FILTER(WHERE s.stage=1) AS seen,count(*) FILTER(WHERE s.stage=2) AS done
        FROM states s JOIN catalog.listing m ON m.card=s.card GROUP BY m.deck)
      SELECT d.id,d.name,d.total, CASE WHEN d.loaded=d.version THEN coalesce(g.seen,0) ELSE d.learning END,
        CASE WHEN d.loaded=d.version THEN coalesce(g.done,0) ELSE d.done END FROM catalog.deck_info d
        LEFT JOIN grades g ON g.deck=d.id ORDER BY d.name COLLATE NOCASE
      """
    ) { r in
      let total = Int(sqlite3_column_int64(r, 2))
      let seen = Int(sqlite3_column_int64(r, 3))
      let done = Int(sqlite3_column_int64(r, 4))
      return (
        DeckEntry(
          url: catalog, title: textColumn(r, 1), exportID: library, count: total,
          scope: sqlite3_column_int64(r, 0)),
        PracticeCounts(new: total - seen - done, learning: seen, done: done)
      )
    }
  }

  func ready(_ scope: Int64) throws -> Bool {
    try query("SELECT loaded=version FROM catalog.deck_info WHERE id=?", [scope]) {
      sqlite3_column_int($0, 0) != 0
    }.first == true
  }
  func storeCards(_ cards: [CloudCard]) throws {
    for c in cards {
      let existing = try query("SELECT pos,version FROM catalog.bodies WHERE id=?", [c.id]) {
        (sqlite3_column_int64($0, 0), sqlite3_column_int64($0, 1))
      }.first
      if let existing, existing.1 > c.version { continue }
      let pos = existing?.0
      if let pos {
        try execute(
          "UPDATE catalog.cards SET ordinal=?,question=?,answer=? WHERE position=\(pos)",
          [c.ordinal], strings: [c.question, c.answer])
        try execute("UPDATE catalog.bodies SET version=? WHERE id=?", [c.version, c.id])
      } else {
        try execute(
          "INSERT INTO catalog.cards(ordinal,question,answer) VALUES(?,?,?)", [c.ordinal],
          strings: [c.question, c.answer])
        try execute(
          "INSERT INTO catalog.bodies(id,version,pos) VALUES(?,?,last_insert_rowid())",
          [c.id, c.version])
      }
    }
  }
  func installWindow(_ page: DeckWindow, scope: Int64) throws {
    guard page.base == (try meta("v2-base")),
      let advertised = try query(
        "SELECT version FROM catalog.deck_info WHERE id=?", [scope],
        read: { sqlite3_column_int64($0, 0) }
      ).first,
      page.version >= advertised
    else { throw PracticeError("Deck changed during download. Reopen it to refresh.") }
    try transaction {
      try execute("DELETE FROM catalog.listing WHERE deck=?", [scope])
      for (rank, m) in page.members.enumerated() {
        guard m.count == 2 else { throw PracticeError("Invalid deck membership.") }
        try execute(
          "INSERT INTO catalog.listing VALUES(?,?,?,?)", [scope, Int64(rank), m[0], m[1]])
      }
      try mergeRows(page.states ?? [])
      try storeCards(page.cards)
      try execute(
        "UPDATE catalog.deck_info SET loaded=?,version=?,total=? WHERE id=?",
        [page.version, page.version, Int64(page.members.count), scope])
    }
  }
  func missing(_ scope: Int64, limit: Int = 24) throws -> [Int64] {
    try query(
      """
      SELECT m.card FROM catalog.listing m LEFT JOIN catalog.bodies b ON b.id=m.card
      LEFT JOIN states s ON s.card=m.card WHERE m.deck=? AND (b.id IS NULL OR b.version<m.version)
      ORDER BY coalesce(s.stage,0)=2,coalesce(s.round,1),m.rank LIMIT ?
      """, [scope, Int64(limit)]
    ) { sqlite3_column_int64($0, 0) }
  }
  func assetsForDeck(_ scope: Int64, offset: Int64) throws -> (Set<String>, Int) {
    var resources = Set<String>()
    let scanned = try query(
      """
      SELECT c.question,c.answer FROM catalog.listing m JOIN catalog.bodies b ON b.id=m.card
        JOIN catalog.cards c ON c.position=b.pos WHERE m.deck=? ORDER BY m.rank LIMIT 32 OFFSET ?
      """, [scope, offset]
    ) { r in
      for i: Int32 in [0, 1] { resources.formUnion(assetNames(textColumn(r, i))) }
    }
    return (resources, scanned.count)
  }
  func hasAsset(_ name: String) throws -> Bool {
    try !query("SELECT 1 FROM catalog.media WHERE name=?", strings: [name]) { _ in true }.isEmpty
  }
  func saveAsset(_ name: String, _ bytes: Data) throws {
    var stmt: OpaquePointer?
    guard
      sqlite3_prepare_v2(db, "INSERT OR REPLACE INTO catalog.media VALUES(?,?)", -1, &stmt, nil)
        == SQLITE_OK, let stmt
    else { throw failure() }
    defer { sqlite3_finalize(stmt) }
    sqlite3_bind_text(stmt, 1, name, -1, transient)
    _ = bytes.withUnsafeBytes { raw in
      sqlite3_bind_blob(stmt, 2, raw.baseAddress, Int32(raw.count), transient)
    }
    guard sqlite3_step(stmt) == SQLITE_DONE else { throw failure() }
  }
}

private let assetPattern = try! NSRegularExpression(
  pattern: #"(?i)(?:\b(?:src|href|poster|data)\s*=\s*["']?|url\(\s*["']?)([^\s"'<>\)]+)"#)
func assetNames(_ html: String) -> Set<String> {
  let s = html as NSString
  var names = Set(
    assetPattern.matches(in: html, range: NSRange(location: 0, length: s.length)).compactMap {
      match -> String? in
      let raw = s.substring(with: match.range(at: 1)).removingPercentEncoding ?? ""
      guard !raw.isEmpty, !raw.contains(":"), !raw.hasPrefix("#"), !raw.hasPrefix("//") else {
        return nil
      }
      return raw.trimmingCharacters(in: CharacterSet(charactersIn: "/")).replacingOccurrences(
        of: "&amp;", with: "&")
    })
  if html.contains(#"\("#) || html.contains(#"\["#) { names.insert("_anki/js/mathjax.js") }
  if html.contains("anki.imageOcclusion") || html.contains("anki.setupImageCloze") {
    names.insert("_anki/js/reviewer.js")
  }
  return names
}

extension SyncStore {
  func fetch<T: Decodable>(_ path: String, _ body: [String: Any], using account: SyncCredentials)
    async throws -> T
  {
    let req = request(
      account.server, path, token: account.token,
      data: try JSONSerialization.data(withJSONObject: body))
    let (data, response) = try await session.data(for: req)
    guard credentials?.token == account.token else { throw CancellationError() }
    _ = try check(response)
    return try JSONDecoder().decode(T.self, from: data)
  }

  func prepareDeck(_ scope: Int64) async throws {
    guard let account = credentials, let db = database, db.incremental else { return }
    if try !db.ready(scope) {
      let data: DeckWindow = try await fetch("v2/open", ["deck": scope], using: account)
      try db.installWindow(data, scope: scope)
    }
    if let next = try db.next(scope), next.position < 0 {
      try await fill(scope, ids: [next.id], db: db, account: account)
    }
  }

  private func fill(_ scope: Int64, ids: [Int64], db: SyncDatabase, account: SyncCredentials)
    async throws
  {
    let page: CardWindow = try await fetch("v2/cards", ["ids": ids], using: account)
    guard page.base == (try db.meta("v2-base")), Set(ids) == Set(page.cards.map(\.id)) else {
      throw PracticeError("This deck changed. Sync to refresh it.")
    }
    try db.transaction { try db.storeCards(page.cards) }
  }

  func asset(_ name: String, library: UUID) async throws -> Data {
    guard let account = credentials, account.library == library, let db = database else {
      throw CancellationError()
    }
    if try db.hasAsset(name) { return try Deck(db.catalog).media(named: name) }
    let revision = try db.meta("v2-seq")
    let key = account.library.uuidString + "/" + revision + "/" + name
    if let existing = assetTasks[key] { return try await existing.value }
    let task = Task<Data, Error> {
      let req = request(
        account.server, "v2/media", token: account.token,
        data: try JSONEncoder().encode(["name": name]))
      let (data, response) = try await session.data(for: req)
      guard self.credentials?.token == account.token, (try db.meta("v2-seq")) == revision else {
        throw CancellationError()
      }
      if (response as? HTTPURLResponse)?.statusCode == 404 { throw URLError(.fileDoesNotExist) }
      _ = try check(response)
      try db.saveAsset(name, data)
      return data
    }
    assetTasks[key] = task
    defer { assetTasks.removeValue(forKey: key) }
    return try await task.value
  }

  private func cacheDeck(_ scope: Int64, account: SyncCredentials, db: SyncDatabase) async throws {
    try await prepareDeck(scope)
    while true {
      try Task.checkCancellation()
      let ids = try db.missing(scope)
      if ids.isEmpty { break }
      try await fill(scope, ids: ids, db: db, account: account)
      await Task.yield()
    }
    var names = Set<String>()
    var offset: Int64 = 0
    while true {
      try Task.checkCancellation()
      let (items, count) = try db.assetsForDeck(scope, offset: offset)
      names.formUnion(items)
      if count < 32 { break }
      offset += 32
      await Task.yield()
    }
    if names.contains("_anki/js/mathjax.js") {
      let list: MediaList = try await fetch("v2/assets", [:], using: account)
      names.formUnion(list.names.filter { $0.hasPrefix("_anki/js/vendor/mathjax/") })
    }
    var visited = Set<String>()
    while let name = names.popFirst() {
      try Task.checkCancellation()
      guard visited.insert(name).inserted else { continue }
      let css = name.lowercased().hasSuffix(".css")
      if !css, try db.hasAsset(name) { continue }
      do {
        let data = try await asset(name, library: account.library)
        if css, let text = String(data: data, encoding: .utf8) { names.formUnion(assetNames(text)) }
      } catch let error as URLError where error.code == .fileDoesNotExist { continue }
    }
  }

  func cacheForOffline(_ scope: Int64? = nil) {
    guard let account = credentials, let db = database, db.incremental else { return }
    if scope == nil { offlineTask?.cancel() } else { prefetchTask?.cancel() }
    let scopes = scope.map { [$0] } ?? entries.compactMap(\.scope)
    let task = Task {
      do {
        for id in scopes {
          try Task.checkCancellation()
          try await cacheDeck(id, account: account, db: db)
        }
        if scope == nil { status = "All decks available offline" }
      } catch {
        if scope == nil && !Task.isCancelled && self.credentials?.token == account.token {
          status = "Offline download paused. " + error.localizedDescription
        }
      }
    }
    if scope == nil { offlineTask = task } else { prefetchTask = task }
  }
}

// The opt-in simulator measurement uses a separate cache and never uploads its test grades.
enum TimingProbe {
  static var enabled: Bool {
    #if DEBUG && targetEnvironment(simulator)
      return ProcessInfo.processInfo.environment["DONKIE_TIMING_RUN"] != nil
    #else
      return false
    #endif
  }
  static var cacheDirectory: String {
    guard enabled, let id = ProcessInfo.processInfo.environment["DONKIE_TIMING_RUN"],
      UUID(uuidString: id) != nil
    else { return "Sync" }
    return "Timing/" + id
  }
  static var offline: Bool {
    enabled && ProcessInfo.processInfo.environment["DONKIE_TEST_OFFLINE"] == "1"
  }
  private static var start: TimeInterval?
  static func tapped() { if enabled { start = ProcessInfo.processInfo.systemUptime } }
  static func painted() {
    guard enabled, let t = start else { return }
    start = nil
    let ms = (ProcessInfo.processInfo.systemUptime - t) * 1000
    let file = URL.applicationSupportDirectory.appending(path: cacheDirectory + "/first-card-ms")
    try? String(ms).write(to: file, atomically: true, encoding: .utf8)
  }
}

#if DEBUG && targetEnvironment(simulator)
  final class OfflineProbe: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
      client?.urlProtocol(self, didFailWithError: URLError(.notConnectedToInternet))
    }
    override func stopLoading() {}
  }
#endif
