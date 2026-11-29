import SQLite3
import XCTest

final class PracticeUITests: XCTestCase {
    func testWholeDeckMissesAndResume() throws {
        let app = XCUIApplication()
        let fixture = try makeDeck()
        let deckName = fixture.deletingPathExtension().lastPathComponent
        app.open(fixture)
        func openDeck() {
            let deck = app.buttons.containing(.staticText, identifier: deckName).firstMatch
            XCTAssertTrue(deck.waitForExistence(timeout: 12), app.debugDescription)
            deck.tap()
        }
        func grade(_ card: Int, _ pass: Int, right: Bool) {
            XCTAssertTrue(app.staticTexts["Pass \(pass)"].waitForExistence(timeout: 8), app.debugDescription)
            let front = app.webViews.staticTexts["Card \(card)"]
            XCTAssertTrue(front.waitForExistence(timeout: 8), app.debugDescription)
            app.buttons["Show answer"].tap()
            XCTAssertTrue(app.webViews.staticTexts["Answer \(card)"].waitForExistence(timeout: 8), app.debugDescription)
            app.buttons[right ? "Right" : "Wrong"].tap()
        }
        grade(1, 1, right: false)
        app.terminate()
        app.launch()
        openDeck()
        grade(2, 1, right: true)
        grade(3, 1, right: false)
        grade(1, 2, right: false)
        grade(3, 2, right: true)
        grade(1, 3, right: true)
        XCTAssertTrue(app.staticTexts["Deck complete"].waitForExistence(timeout: 5))
        app.buttons["Practice again"].tap()
        XCTAssertTrue(app.webViews.staticTexts["Card 1"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Card 1 of 3"].exists)
    }

    private func makeDeck() throws -> URL {
        let id = UUID().uuidString
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(id + ".ankipractice")
        var db: OpaquePointer?
        guard sqlite3_open(url.path, &db) == SQLITE_OK else { throw CocoaError(.fileWriteUnknown) }
        defer { sqlite3_close(db) }
        let sql = """
        PRAGMA application_id=1095782987;
        PRAGMA user_version=1;
        CREATE TABLE deck (name TEXT, id TEXT);
        INSERT INTO deck VALUES ('\(id)', '\(id)');
        CREATE TABLE cards (position INTEGER PRIMARY KEY, ordinal INTEGER, question TEXT, answer TEXT);
        CREATE TABLE media (name TEXT PRIMARY KEY, data BLOB);
        INSERT INTO cards VALUES (0,0,'Card 1','Answer 1'),(1,0,'Card 2','Answer 2'),(2,0,'Card 3','Answer 3');
        """
        guard sqlite3_exec(db, sql, nil, nil, nil) == SQLITE_OK else { throw CocoaError(.fileWriteUnknown) }
        return url
    }
}
