import Foundation
import SQLite3

struct PracticeError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

struct DeckEntry: Identifiable, Hashable {
    let url: URL
    let title: String
    let exportID: UUID
    let count: Int
    var scope: Int64? = nil
    var id: String { url.absoluteString + (scope.map { "#"+String($0) } ?? "") }
}

final class Deck {
    private var db: OpaquePointer?
    var fetchMedia: (@MainActor (String) async throws -> Data)?
    let url: URL
    private let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

    init(_ url: URL) throws {
        self.url = url
        guard sqlite3_open_v2(url.path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK else {
            sqlite3_close(db)
            db = nil
            throw PracticeError("This deck could not be opened.")
        }
        guard try integer("PRAGMA application_id") == 1095782987,
              try integer("PRAGMA user_version") == 1 else {
            throw PracticeError("Choose a deck created with Export for iPhone in donkie.")
        }
    }

    deinit { sqlite3_close(db) }

    private func query<T>(_ sql: String, read: (OpaquePointer) throws -> T) throws -> T {
        var result: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &result, nil) == SQLITE_OK, let result else {
            throw PracticeError("The practice deck is damaged.")
        }
        defer { sqlite3_finalize(result) }
        return try read(result)
    }

    private func next(_ statement: OpaquePointer) throws {
        guard sqlite3_step(statement) == SQLITE_ROW else { throw PracticeError("A deck item is missing.") }
    }

    private func integer(_ sql: String) throws -> Int {
        try query(sql) { row in
            try next(row)
            return Int(sqlite3_column_int64(row, 0))
        }
    }

    func entry() throws -> DeckEntry {
        let (title, id) = try query("SELECT name, id FROM deck LIMIT 1") { row in
            try next(row)
            guard let title = sqlite3_column_text(row, 0), let raw = sqlite3_column_text(row, 1),
                  let id = UUID(uuidString: String(cString: raw)) else { throw PracticeError("Invalid deck information.") }
            return (String(cString: title), id)
        }
        return DeckEntry(url: url, title: title, exportID: id, count: try integer("SELECT count(*) FROM cards"))
    }

    func card(at position: Int, answer: Bool) throws -> (Int, String) {
        let side = answer ? "answer" : "question"
        return try query("SELECT ordinal, \(side) FROM cards WHERE position=?") { row in
            sqlite3_bind_int64(row, 1, Int64(position))
            try next(row)
            guard let html = sqlite3_column_text(row, 1) else { throw PracticeError("The card is empty.") }
            return (Int(sqlite3_column_int(row, 0)), String(cString: html))
        }
    }

    func media(named name: String) throws -> Data {
        try query("SELECT data FROM media WHERE name=?") { row in
            sqlite3_bind_text(row, 1, name, -1, transient)
            try next(row)
            let size = Int(sqlite3_column_bytes(row, 0))
            guard size > 0, let bytes = sqlite3_column_blob(row, 0) else { return Data() }
            return Data(bytes: bytes, count: size)
        }
    }
}

struct PracticeCounts {
    let new: Int
    let learning: Int
    let done: Int
    var total: Int { new + learning + done }
}

/// Positions are assigned by the desktop exporter in first-pass order.
struct Pass: Codable {
    var cards: [Int]
    var index = 0
    var misses: [Int] = []
    var number = 1
    struct Answer: Codable {
        let id: UUID
        let right: Bool
        let pass: Int
        let completedCards: [Int]?
    }
    var history: [Answer]?
    // Older checkpoints only recorded grades.
    var currentShown: Bool?

    init(count: Int) { cards = Array(0..<count) }
    var finished: Bool { cards.isEmpty }

    func counts(total: Int) -> PracticeCounts {
        let pending = cards.count - index + misses.count
        let unseen = number == 1 && !finished ? cards.count - index - (currentShown == true ? 1 : 0) : 0
        return PracticeCounts(new: unseen, learning: pending - unseen, done: total - pending)
    }

    mutating func grade(right: Bool) {
        if history == nil { history = [] }
        history?.append(Answer(id: UUID(), right: right, pass: number,
                               completedCards: index + 1 == cards.count ? cards : nil))
        currentShown = false
        if !right { misses.append(cards[index]) }
        index += 1
        if index == cards.count {
            cards = misses
            misses = []
            index = 0
            if !finished { number += 1 }
        }
    }
    mutating func undo(count: Int) throws {
        guard let answer = history?.popLast() else { return }
        if let completed = answer.completedCards {
            misses = cards
            cards = completed
            index = cards.count
        }
        guard cards.indices.contains(index - 1), (0..<count).contains(cards[index - 1]),
              answer.right || misses.last == cards[index - 1] else {
            throw PracticeError("This saved answer could not be restored.")
        }
        index -= 1
        if !answer.right { misses.removeLast() }
        number = answer.pass
        currentShown = true
    }
}

struct Checkpoint {
    let url: URL

    init(for deck: DeckEntry) throws {
        let dir = URL.applicationSupportDirectory.appending(path: "Passes", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        url = dir.appending(component: deck.exportID.uuidString + ".json")
    }

    func load(count: Int) throws -> Pass {
        guard FileManager.default.fileExists(atPath: url.path) else { return Pass(count: count) }
        let saved = try JSONDecoder().decode(Pass.self, from: Data(contentsOf: url))
        guard saved.finished || saved.cards.indices.contains(saved.index),
              (saved.cards + saved.misses).allSatisfy({ (0..<count).contains($0) }) else {
            return Pass(count: count)
        }
        return saved
    }

    func save(_ pass: Pass) throws {
        try JSONEncoder().encode(pass).write(to: url, options: .atomic)
    }
}
