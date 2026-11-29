import Foundation
import SQLite3

struct GradeUndo: Codable, Equatable {
  struct Change: Codable, Equatable {
    let card: Int64
    let epoch: Int64
    let roundBefore: Int64
    let stageAfter: Int64
    let roundAfter: Int64
  }
  let id: UUID
  let deck: Int64
  let stamp: Int64
  let answer: Change
  var newlySeen: Change?
  var undoStamp: Int64?
  var undone: Int64?
  var unseen: Int64?
}

extension SyncDatabase {
  func initializeHistory() throws {
    try execute(
      "CREATE TABLE IF NOT EXISTS review_history(id TEXT PRIMARY KEY,deck INTEGER NOT NULL,stamp INTEGER NOT NULL,body TEXT NOT NULL,dirty INTEGER NOT NULL)"
    )
    try execute(
      "CREATE INDEX IF NOT EXISTS review_stack ON review_history(deck,stamp DESC,id DESC) WHERE json_extract(body,'$.undone') IS NULL"
    )
    try execute(
      "CREATE INDEX IF NOT EXISTS review_clock ON review_history(coalesce(json_extract(body,'$.undoStamp'),stamp))"
    )
    try execute(
      "CREATE INDEX IF NOT EXISTS review_latest ON review_history(deck,coalesce(json_extract(body,'$.undoStamp'),stamp) DESC,id DESC)"
    )
    try execute("CREATE INDEX IF NOT EXISTS review_dirty ON review_history(dirty) WHERE dirty=1")
    try execute(
      "CREATE INDEX IF NOT EXISTS review_reverted ON review_history(json_extract(body,'$.answer.card'),json_extract(body,'$.undone'))"
    )
    try execute(
      "CREATE INDEX IF NOT EXISTS review_unseen ON review_history(json_extract(body,'$.newlySeen.card'),json_extract(body,'$.unseen'))"
    )
  }

  private func encoded(_ grade: GradeUndo) throws -> String {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .sortedKeys
    return String(decoding: try encoder.encode(grade), as: UTF8.self)
  }

  private func save(_ grade: GradeUndo, dirty: Bool = true) throws {
    try execute(
      "INSERT OR REPLACE INTO review_history(deck,stamp,dirty,id,body) VALUES(?,?,?,?,?)",
      [grade.deck, grade.stamp, dirty ? 1 : 0], strings: [grade.id.uuidString, try encoded(grade)])
  }

  private func decode(_ text: String) throws -> GradeUndo {
    try JSONDecoder().decode(GradeUndo.self, from: Data(text.utf8))
  }

  private func matchesEpoch(_ change: GradeUndo.Change, _ epoch: Int64) throws -> Bool {
    if change.epoch == epoch { return true }
    guard epoch > change.epoch else { return false }
    let range = [change.card, change.epoch + 1, epoch]
    let count = try query(
      """
      SELECT count(*) FROM (
        SELECT json_extract(body,'$.undone') FROM review_history WHERE json_extract(body,'$.answer.card')=?
          AND json_extract(body,'$.undone') BETWEEN ? AND ? UNION
        SELECT json_extract(body,'$.unseen') FROM review_history WHERE json_extract(body,'$.newlySeen.card')=?
          AND json_extract(body,'$.unseen') BETWEEN ? AND ?)
      """, range + range
    ) { sqlite3_column_int64($0, 0) }.first
    return count == epoch - change.epoch
  }

  func lastAnswer(in scope: Int64) throws -> GradeUndo? {
    let members = incremental ? "catalog.listing" : "catalog.members"
    var offset: Int64 = 0
    while true {
      let candidates = try query(
        """
        SELECT h.body,s.epoch FROM review_history h JOIN states s ON s.card=json_extract(h.body,'$.answer.card')
        WHERE h.deck=? AND json_extract(h.body,'$.undone') IS NULL AND s.stage=json_extract(h.body,'$.answer.stageAfter')
        AND s.round=json_extract(h.body,'$.answer.roundAfter')
        AND EXISTS(SELECT 1 FROM \(members) m WHERE m.deck=h.deck AND m.card=s.card)
        ORDER BY h.stamp DESC,h.id DESC LIMIT 16 OFFSET ?
        """, [scope, offset]
      ) { (String(cString: sqlite3_column_text($0, 0)), sqlite3_column_int64($0, 1)) }
      for (text, epoch) in candidates {
        let grade = try decode(text)
        if try matchesEpoch(grade.answer, epoch) { return grade }
      }
      if candidates.count < 16 { return nil }
      offset += 16
    }
  }

  private func nextStamp() throws -> Int64 {
    let clock = try query(
      "SELECT coalesce(max(coalesce(json_extract(body,'$.undoStamp'),stamp)),0) FROM review_history"
    ) { sqlite3_column_int64($0, 0) }[0]
    return max(clock + 1, Int64(Date().timeIntervalSince1970 * 1_000_000))
  }

  func restoredCard(in scope: Int64) throws -> Int64 {
    try query(
      """
      WITH latest AS (SELECT body FROM review_history WHERE deck=?
        ORDER BY coalesce(json_extract(body,'$.undoStamp'),stamp) DESC,id DESC LIMIT 1)
      SELECT s.card FROM latest JOIN states s ON s.card=json_extract(body,'$.answer.card')
      WHERE s.epoch=json_extract(body,'$.undone') AND s.stage=1 AND s.round=json_extract(body,'$.answer.roundBefore')
      """, [scope]
    ) { sqlite3_column_int64($0, 0) }.first ?? 0
  }

  func recordAnswer(_ card: SyncedCard, right: Bool, in scope: Int64) throws -> UUID? {
    var id: UUID?
    try transaction {
      let round = Int64(card.round)
      let stage: Int64 = right ? 2 : 1
      let after = right ? round : round + 1
      guard
        let epoch = try query(
          "UPDATE states SET stage=?,round=?,dirty=1 WHERE card=? AND stage=1 AND round=? RETURNING epoch",
          [stage, after, card.id, round], read: { sqlite3_column_int64($0, 0) }
        ).first
      else { return }
      let stamp = try nextStamp()
      let grade = GradeUndo(
        id: UUID(), deck: scope, stamp: stamp,
        answer: .init(
          card: card.id, epoch: epoch, roundBefore: round, stageAfter: stage, roundAfter: after))
      try save(grade)
      id = grade.id
    }
    return id
  }

  func markSeen(_ card: SyncedCard, following id: UUID?) throws {
    try transaction {
      guard let change = try seen(card), let id,
        let text = try query(
          "SELECT body FROM review_history WHERE id=?", strings: [id.uuidString],
          read: { String(cString: sqlite3_column_text($0, 0)) }
        ).first
      else { return }
      var grade = try decode(text)
      guard grade.undone == nil, grade.newlySeen == nil, grade.answer.card != card.id else {
        return
      }
      grade.newlySeen = change
      try save(grade)
    }
  }

  func undo(_ expected: UUID, in scope: Int64) throws -> Bool {
    func restore(_ change: GradeUndo.Change, stage: Int64) throws -> Int64? {
      guard
        let epoch = try query(
          "SELECT epoch FROM states WHERE card=? AND stage=? AND round=?",
          [change.card, change.stageAfter, change.roundAfter], read: { sqlite3_column_int64($0, 0) }
        ).first,
        try matchesEpoch(change, epoch)
      else { return nil }
      try execute(
        "UPDATE states SET epoch=epoch+1,stage=?,round=?,dirty=1 WHERE card=?",
        [stage, change.roundBefore, change.card])
      return epoch + 1
    }
    var restored = false
    try transaction {
      guard var grade = try lastAnswer(in: scope), grade.id == expected,
        let epoch = try restore(grade.answer, stage: 1)
      else { return }
      grade.undoStamp = try nextStamp()
      grade.undone = epoch
      if let next = grade.newlySeen { grade.unseen = try restore(next, stage: 0) }
      try save(grade)
      restored = true
    }
    return restored
  }

  /// Reconstruct the remaining stack of a matching offline import, oldest stamp first.
  func importHistory(_ saved: Pass, cards: [Int64], scope: Int64) throws {
    var pass = saved
    var resolved = Set<Int64>()
    let start = try nextStamp()
    while let answer = pass.history?.last {
      var reveal: GradeUndo.Change?
      if pass.number == 1, pass.currentShown == true, !pass.finished {
        let card = cards[pass.cards[pass.index]]
        reveal = .init(card: card, epoch: 0, roundBefore: 1, stageAfter: 1, roundAfter: 1)
      }
      try pass.undo(count: cards.count)
      let round = Int64(answer.pass)
      let grade = GradeUndo(
        id: answer.id, deck: scope, stamp: start + Int64(pass.history?.count ?? 0),
        answer: .init(
          card: cards[pass.cards[pass.index]], epoch: 0, roundBefore: round,
          stageAfter: answer.right ? 2 : 1, roundAfter: answer.right ? round : round + 1),
        newlySeen: reveal)
      // A finished card may have been answered several passes before the checkpoint.
      if resolved.insert(grade.answer.card).inserted {
        try execute(
          "UPDATE states SET round=?,dirty=1 WHERE card=? AND epoch=0 AND stage=?",
          [grade.answer.roundAfter, grade.answer.card, grade.answer.stageAfter])
      }
      try save(grade)
    }
  }

  func outgoingHistory() throws -> [GradeUndo] {
    try query("SELECT body FROM review_history WHERE dirty=1 ORDER BY stamp,id LIMIT 100") {
      String(cString: sqlite3_column_text($0, 0))
    }.map(decode)
  }

  func mergeHistory(_ incoming: [GradeUndo], sent: [GradeUndo]) throws -> Bool {
    for item in sent {
      try execute(
        "UPDATE review_history SET dirty=0 WHERE id=? AND body=?",
        strings: [item.id.uuidString, try encoded(item)])
    }
    var changed = false
    for var item in incoming {
      let existing = try query(
        "SELECT body,dirty FROM review_history WHERE id=?", strings: [item.id.uuidString]
      ) {
        (String(cString: sqlite3_column_text($0, 0)), sqlite3_column_int($0, 1) != 0)
      }.first
      if let existing {
        let local = try decode(existing.0)
        if item.newlySeen == nil { item.newlySeen = local.newlySeen }
        if let stamp = local.undoStamp { item.undoStamp = max(stamp, item.undoStamp ?? 0) }
        if let epoch = local.undone { item.undone = max(epoch, item.undone ?? 0) }
        if let epoch = local.unseen { item.unseen = max(epoch, item.unseen ?? 0) }
        if item == local { continue }
      }
      try save(item, dirty: existing?.1 == true)
      changed = true
    }
    return changed
  }
}
