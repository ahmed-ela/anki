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
        func checkCounts(_ new: Int, _ learning: Int, _ done: Int) {
            let counts = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@ AND label CONTAINS %@",
                "New \(new)", "Learning \(learning)", "Done \(done)")).firstMatch
            XCTAssertTrue(counts.waitForExistence(timeout: 5), app.debugDescription)
        }
        func grade(_ card: Int, _ pass: Int, right: Bool, counts: (Int, Int, Int)) {
            XCTAssertTrue(app.staticTexts["Pass \(pass)"].waitForExistence(timeout: 8), app.debugDescription)
            let front = app.webViews.staticTexts["Card \(card)"]
            XCTAssertTrue(front.waitForExistence(timeout: 8), app.debugDescription)
            checkCounts(counts.0, counts.1, counts.2)
            app.buttons["Show answer"].tap()
            checkCounts(counts.0, counts.1, counts.2)
            XCTAssertTrue(app.webViews.staticTexts["Answer \(card)"].waitForExistence(timeout: 8), app.debugDescription)
            app.buttons[right ? "Right" : "Wrong"].tap()
        }
        grade(1, 1, right: false, counts: (2, 1, 0))
        app.terminate()
        app.launch()
        openDeck()
        grade(2, 1, right: true, counts: (1, 2, 0))
        grade(3, 1, right: false, counts: (0, 2, 1))
        grade(1, 2, right: false, counts: (0, 2, 1))
        grade(3, 2, right: true, counts: (0, 2, 1))
        grade(1, 3, right: true, counts: (0, 1, 2))
        XCTAssertTrue(app.staticTexts["Deck complete"].waitForExistence(timeout: 5))
        checkCounts(0, 0, 3)
        app.terminate()
        app.launch()
        checkCounts(0, 0, 3)
        openDeck()
        app.buttons["Practice again"].tap()
        checkCounts(2, 1, 0)
        XCTAssertTrue(app.webViews.staticTexts["Card 1"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Card 1 of 3"].exists)
    }

    func testUndoPracticeAnswers() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.open(try makeDeck())
        let undo = app.buttons["Undo last answer"]
        let show = app.buttons["Show answer"]
        XCTAssertTrue(show.waitForExistence(timeout: 10))
        XCTAssertFalse(undo.isEnabled)

        func grade(_ result: String) {
            show.tap()
            app.buttons[result].tap()
        }
        func checkRestored(_ card: Int, new: Int, done: Int) {
            XCTAssertTrue(app.webViews.staticTexts["Answer \(card)"].waitForExistence(timeout: 5))
            XCTAssertTrue(app.buttons["Wrong"].exists)
            XCTAssertFalse(undo.isEnabled)
            let counts = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@ AND label CONTAINS %@", "New \(new)", "Learning 1", "Done \(done)")).firstMatch
            XCTAssertTrue(counts.exists)
        }

        grade("Wrong")
        XCTAssertTrue(app.webViews.staticTexts["Card 2"].waitForExistence(timeout: 5))
        if ProcessInfo.processInfo.environment["DONKIE_TEST_SHAKE"] == "1" {
            app.webViews.staticTexts["Card 2"].tap()
            // The host sends a simulator device shake while this test waits.
            XCTContext.runActivity(named: "Waiting for simulator shake") { _ in
                let confirm = app.alerts.buttons["Undo"]
                XCTAssertTrue(confirm.waitForExistence(timeout: 45), app.debugDescription)
                if confirm.exists { confirm.tap() }
            }
        } else {
            undo.tap()
        }
        checkRestored(1, new: 2, done: 0)
        app.buttons["Right"].tap()
        grade("Right")
        grade("Wrong")
        XCTAssertTrue(app.staticTexts["Pass 2"].waitForExistence(timeout: 5))
        undo.tap()
        checkRestored(3, new: 0, done: 2)
        XCTAssertTrue(app.staticTexts["Pass 1"].exists)
        app.buttons["Right"].tap()
        XCTAssertTrue(app.staticTexts["Deck complete"].waitForExistence(timeout: 5))
        undo.tap()
        checkRestored(3, new: 0, done: 2)
    }

    func testUndoSyncedAnswer() throws {
        continueAfterFailure = false
        guard ProcessInfo.processInfo.environment["DONKIE_TEST_SYNC_UNDO"] == "1" else {
            throw XCTSkip("Requires the isolated three-card sync fixture.")
        }
        let app = XCUIApplication()
        app.launch()
        let entry = app.buttons.containing(.staticText, identifier: "Sync verification").firstMatch
        let search = app.searchFields.firstMatch
        if !search.isHittable { app.swipeDown() }
        search.tap()
        search.typeText("Sync verification")
        XCTAssertTrue(entry.waitForExistence(timeout: 20), app.debugDescription)
        entry.tap()
        XCTAssertTrue(app.webViews.staticTexts["Sync card 1"].waitForExistence(timeout: 15))
        app.buttons["Show answer"].tap()
        app.buttons["Right"].tap()
        XCTAssertTrue(app.buttons["Show answer"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS 'New 1' AND label CONTAINS 'Learning 1' AND label CONTAINS 'Done 1'")).firstMatch.exists)
        if let value = ProcessInfo.processInfo.environment["DONKIE_TEST_UPLOAD_RECEIPT"],
           let receipt = UUID(uuidString: value) {
            let path = FileManager.default.temporaryDirectory.appendingPathComponent(receipt.uuidString)
            XCTContext.runActivity(named: "Waiting for fixture grade upload") { _ in
                let uploaded = XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in
                    FileManager.default.fileExists(atPath: path.path)
                }, object: nil)
                XCTAssertEqual(XCTWaiter.wait(for: [uploaded], timeout: 30), .completed)
            }
        }
        app.buttons["Undo last answer"].tap()
        XCTAssertTrue(app.webViews.staticTexts["Sync answer 1"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS 'New 2' AND label CONTAINS 'Learning 1' AND label CONTAINS 'Done 0'")).firstMatch.exists)
        app.navigationBars.buttons.element(boundBy: 0).tap()
        let sync = app.buttons["Sync now"]
        if sync.exists && sync.isEnabled { sync.tap() }
    }

    func testLivePairedLibraryResumesDesktopPass() throws {
        guard ProcessInfo.processInfo.environment["DONKIE_TEST_EXISTING_FIXTURE"] == "1" else { throw XCTSkip("Requires an isolated signed-in fixture library.") }
        let app = XCUIApplication()
        app.launch()
        let deck = app.buttons.containing(.staticText, identifier: "Sync verification").firstMatch
        XCTAssertTrue(deck.waitForExistence(timeout: 60), app.debugDescription)
        deck.tap()
        XCTAssertTrue(app.webViews.staticTexts["Sync card 3"].waitForExistence(timeout: 12), app.debugDescription)
        app.buttons["Show answer"].tap()
        XCTAssertTrue(app.webViews.staticTexts["Sync answer 3"].waitForExistence(timeout: 8))
        app.buttons["Right"].tap()
        XCTAssertTrue(app.webViews.staticTexts["Sync card 2"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Pass 2"].exists)
        app.navigationBars.buttons.element(boundBy: 0).tap()
        app.navigationBars.buttons["Sync now"].tap()
        XCTAssertTrue(app.staticTexts["Up to date"].waitForExistence(timeout: 15))
    }

    func testGoogleSignInDownloadsAccountLibrary() throws {
        guard let email = ProcessInfo.processInfo.environment["DONKIE_TEST_GOOGLE_EMAIL"] else {
            throw XCTSkip("Requires an interactive Google account and an isolated simulator.")
        }
        let app = XCUIApplication()
        app.launch()
        if !app.buttons["Sign in with Google"].exists { app.navigationBars.buttons["Account"].tap() }
        app.buttons["Sign in with Google"].firstMatch.tap()
        let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
        XCTAssertTrue(safari.wait(for: .runningForeground, timeout: 20))
        // The host completes Google's consent flow for this device's challenge.
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let deadline = Date().addingTimeInterval(600)
        while Date() < deadline {
            let returnButtons = [safari.buttons["Open"].firstMatch, springboard.buttons["Open"].firstMatch]
            if let button = returnButtons.first(where: { $0.exists && $0.isHittable }) {
                button.tap()
                break
            }
            if app.staticTexts["Downloading decks…"].exists || app.staticTexts["Up to date"].exists { break }
            RunLoop.current.run(until: Date().addingTimeInterval(1))
        }
        XCTAssertTrue(app.staticTexts["Up to date"].waitForExistence(timeout: 900))
        app.navigationBars.buttons["Account"].tap()
        XCTAssertTrue(app.staticTexts[email].waitForExistence(timeout: 10) || app.buttons[email].exists, app.debugDescription)
    }

    func testFirstCloudCardAppears() throws {
        let env = ProcessInfo.processInfo.environment
        guard let run=env["DONKIE_TIMING_RUN"],let name=env["DONKIE_TIMING_DECK"] else {throw XCTSkip("Requires a signed-in simulator and a known nonempty deck.")}
        let app=XCUIApplication()
        app.launchEnvironment["DONKIE_TIMING_RUN"]=run
        app.launchEnvironment["DONKIE_TEST_OFFLINE"]=env["DONKIE_TEST_OFFLINE"]
        app.launch()
        let deck=app.buttons.containing(.staticText,identifier:name).firstMatch
        if env["DONKIE_TIMING_SEARCH"]=="1" {
            let search=app.searchFields.firstMatch
            if !search.isHittable {app.swipeDown()}
            search.tap();search.typeText(name)
        }
        XCTAssertTrue(deck.waitForExistence(timeout:45))
        deck.tap()
        XCTAssertTrue(app.buttons["Show answer"].waitForExistence(timeout:15))
        XCTAssertTrue(app.webViews.firstMatch.waitForExistence(timeout:10))
        Thread.sleep(forTimeInterval:2)
    }

    func testImportedSubdeckWithMissingParent() throws {
        let app = XCUIApplication()
        let root = "! Outline " + UUID().uuidString
        let name = root + "::Chapter::Lesson"
        app.open(try makeDeck(title: name))
        XCTAssertTrue(app.buttons["Show answer"].waitForExistence(timeout: 12))
        app.navigationBars.buttons.element(boundBy: 0).tap()
        let expandRoot = app.buttons["Expand " + root]
        XCTAssertTrue(expandRoot.waitForExistence(timeout: 8))
        expandRoot.tap()
        app.buttons["Expand Chapter"].tap()
        let lesson = app.buttons.containing(.staticText, identifier: "Lesson").firstMatch
        XCTAssertTrue(lesson.waitForExistence(timeout: 5))
        lesson.tap()
        XCTAssertTrue(app.webViews.staticTexts["Card 1"].waitForExistence(timeout: 8))
        app.navigationBars.buttons.element(boundBy: 0).tap()
        app.buttons["Collapse " + root].tap()
        XCTAssertFalse(lesson.exists)
    }

    func testSyncedDeckOutline() throws {
        let env = ProcessInfo.processInfo.environment
        guard let path = env["DONKIE_TEST_DECK_PATH"], let rawTotals = env["DONKIE_TEST_DECK_TOTALS"] else {
            throw XCTSkip("Requires a signed-in simulator and a known three-level branch.")
        }
        let names = path.components(separatedBy: "::")
        let totals = rawTotals.components(separatedBy: ",").compactMap(Int.init)
        guard names.count == 3, totals.count == 3 else {
            XCTFail("Expected three deck names and totals.")
            return
        }
        let app = XCUIApplication()
        app.launchEnvironment["DONKIE_TIMING_RUN"] = UUID().uuidString
        app.launch()

        func arrow(_ open: Bool, _ level: Int) -> XCUIElement {
            app.buttons[(open ? "Collapse " : "Expand ") + names[level]].firstMatch
        }
        func deck(_ name: String) -> XCUIElement {
            app.buttons.containing(.staticText, identifier: name).firstMatch
        }
        func verifyStudy(_ level: Int) {
            deck(names[level]).tap()
            XCTAssertTrue(app.buttons["Show answer"].waitForExistence(timeout: 30))
            XCTAssertTrue(app.navigationBars[names[0...level].joined(separator: "::")].exists)
            let counts = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@ AND label CONTAINS %@", "New ", "Learning ", "Done ")).firstMatch
            let ungrouped = counts.label.replacingOccurrences(of: Locale.current.groupingSeparator ?? ",", with: "")
            let values = ungrouped.components(separatedBy: CharacterSet.decimalDigits.inverted).compactMap(Int.init)
            XCTAssertEqual(values.count, 3)
            XCTAssertEqual(values.reduce(0, +), totals[level])
            app.navigationBars.buttons.element(boundBy: 0).tap()
        }

        // Relaunch uses this simulator's disclosure preferences. Start collapsed in either case.
        XCTAssertTrue(deck(names[0]).waitForExistence(timeout: 45))
        if arrow(true, 0).exists { arrow(true, 0).tap() }
        XCTAssertFalse(deck(names[1]).exists)
        arrow(false, 0).tap()
        XCTAssertTrue(deck(names[1]).waitForExistence(timeout: 5))
        if arrow(true, 1).exists { arrow(true, 1).tap() }
        XCTAssertFalse(deck(names[2]).exists)
        arrow(false, 1).tap()
        XCTAssertTrue(deck(names[2]).waitForExistence(timeout: 5))
        verifyStudy(2)
        verifyStudy(1)
        verifyStudy(0)

        app.terminate()
        app.launch()
        XCTAssertTrue(deck(names[2]).waitForExistence(timeout: 15))
        arrow(true, 0).tap()
        XCTAssertFalse(deck(names[2]).exists)
        let search = app.searchFields.firstMatch
        if !search.isHittable { app.swipeDown() }
        search.tap()
        search.typeText(names[2])
        XCTAssertTrue(deck(path).waitForExistence(timeout: 8))
        deck(path).tap()
        XCTAssertTrue(app.buttons["Show answer"].waitForExistence(timeout: 15))
    }

    func testMacEditReachesPreviouslyCachedDeck() throws {
        guard ProcessInfo.processInfo.environment["DONKIE_TEST_LIVE_EDIT"]=="1" else {throw XCTSkip("Requires the isolated sync verification deck and a published edit.")}
        let app=XCUIApplication()
        app.launch()
        let deck=app.buttons.containing(.staticText,identifier:"Sync verification").firstMatch
        XCTAssertTrue(deck.waitForExistence(timeout:15))
        if app.buttons["Sync now"].isEnabled {app.buttons["Sync now"].tap()}
        XCTAssertTrue(app.staticTexts["Up to date"].waitForExistence(timeout:15))
        deck.tap()
        XCTAssertTrue(app.webViews.staticTexts["Incremental update verified"].waitForExistence(timeout:15))
        app.buttons["Show answer"].tap()
        XCTAssertTrue(app.webViews.staticTexts["Updated without a collection download"].waitForExistence(timeout:8))
    }

    private func makeDeck(title: String? = nil) throws -> URL {
        let id = UUID().uuidString
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(id + ".ankipractice")
        var db: OpaquePointer?
        guard sqlite3_open(url.path, &db) == SQLITE_OK else { throw CocoaError(.fileWriteUnknown) }
        defer { sqlite3_close(db) }
        let deckName = (title ?? id).replacingOccurrences(of: "'", with: "''")
        let sql = """
        PRAGMA application_id=1095782987;
        PRAGMA user_version=1;
        CREATE TABLE deck (name TEXT, id TEXT);
        INSERT INTO deck VALUES ('\(deckName)', '\(id)');
        CREATE TABLE cards (position INTEGER PRIMARY KEY, ordinal INTEGER, question TEXT, answer TEXT);
        CREATE TABLE media (name TEXT PRIMARY KEY, data BLOB);
        INSERT INTO cards VALUES (0,0,'Card 1','Answer 1'),(1,0,'Card 2','Answer 2'),(2,0,'Card 3','Answer 3');
        """
        guard sqlite3_exec(db, sql, nil, nil, nil) == SQLITE_OK else { throw CocoaError(.fileWriteUnknown) }
        return url
    }
}
