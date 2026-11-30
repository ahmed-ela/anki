import SQLite3
import XCTest

final class PracticeUITests: XCTestCase {
    private func tapCard(_ app: XCUIApplication, right: Bool) {
        app.webViews.firstMatch.coordinate(withNormalizedOffset: CGVector(dx: right ? 0.8 : 0.2, dy: 0.55)).tap()
    }

    func testTapToRevealAndGrade() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.open(try makeDeck(firstQuestion: "<button>Hint</button><p>Card 1</p><div style=height:140vh></div>"))
        let show = app.buttons["Show answer"], wrong = app.buttons["Wrong"]
        XCTAssertTrue(show.waitForExistence(timeout: 10))
        app.webViews.buttons["Hint"].tap()
        XCTAssertTrue(show.exists)
        app.webViews.firstMatch.swipeUp()
        XCTAssertTrue(show.exists)
        tapCard(app, right: false)
        XCTAssertTrue(app.webViews.staticTexts["Answer 1"].waitForExistence(timeout: 5))
        tapCard(app, right: false)
        XCTAssertTrue(app.webViews.staticTexts["Card 2"].waitForExistence(timeout: 5))
        tapCard(app, right: true)
        XCTAssertTrue(app.webViews.staticTexts["Answer 2"].waitForExistence(timeout: 5))
        tapCard(app, right: true)
        XCTAssertTrue(app.webViews.staticTexts["Card 3"].waitForExistence(timeout: 5))
        app.staticTexts["Card 3 of 3"].tap()
        XCTAssertTrue(wrong.waitForExistence(timeout: 5))
        app.buttons["Right"].tap()
        XCTAssertTrue(app.staticTexts["Pass 2"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.webViews.staticTexts["Card 1"].exists)
        show.tap()
        XCTAssertTrue(app.webViews.staticTexts["Answer 1"].waitForExistence(timeout: 5))
        tapCard(app, right: true)
        XCTAssertTrue(app.staticTexts["Deck complete"].waitForExistence(timeout: 5))
        app.buttons["Undo last answer"].tap()
        XCTAssertTrue(show.waitForExistence(timeout: 5))
        XCTAssertTrue(app.webViews.staticTexts["Card 1"].waitForExistence(timeout: 5))
    }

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
        let fixture = try makeDeck()
        app.open(fixture)
        let undo = app.buttons["Undo last answer"]
        let show = app.buttons["Show answer"]
        XCTAssertTrue(show.waitForExistence(timeout: 10))
        XCTAssertFalse(undo.isEnabled)

        func grade(_ result: String) {
            show.tap()
            app.buttons[result].tap()
        }
        func checkRestored(_ card: Int, new: Int, done: Int) {
            XCTAssertTrue(app.webViews.staticTexts["Card \(card)"].waitForExistence(timeout: 8))
            XCTAssertTrue(show.exists)
            XCTAssertFalse(app.buttons["Wrong"].exists)
            let counts = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@ AND label CONTAINS %@", "New \(new)", "Learning 1", "Done \(done)")).firstMatch
            XCTAssertTrue(counts.exists)
        }

        grade("Wrong")
        XCTAssertTrue(app.webViews.staticTexts["Card 2"].waitForExistence(timeout: 5))
        app.open(try makeDeck())
        XCTAssertFalse(undo.isEnabled)
        app.terminate()
        app.open(fixture)
        if ProcessInfo.processInfo.environment["DONKIE_TEST_SHAKE"] == "1" {
            app.webViews.staticTexts["Card 2"].tap()
            XCTContext.runActivity(named: "Waiting for simulator shake") { _ in
                XCTAssertTrue(app.webViews.staticTexts["Card 1"].waitForExistence(timeout: 25))
                XCTAssertFalse(app.alerts.firstMatch.exists)
            }
        } else {
            undo.tap()
        }
        checkRestored(1, new: 2, done: 0)
        XCTAssertFalse(undo.isEnabled)
        grade("Right")
        grade("Right")
        grade("Wrong")
        XCTAssertTrue(app.staticTexts["Pass 2"].waitForExistence(timeout: 5))
        undo.tap()
        checkRestored(3, new: 0, done: 2)
        XCTAssertTrue(app.staticTexts["Pass 1"].exists)
        grade("Right")
        XCTAssertTrue(app.staticTexts["Deck complete"].waitForExistence(timeout: 5))
        app.terminate()
        app.open(fixture)
        undo.tap()
        checkRestored(3, new: 0, done: 2)
        undo.tap()
        checkRestored(2, new: 1, done: 1)
        undo.tap()
        checkRestored(1, new: 2, done: 0)
        XCTAssertFalse(undo.isEnabled)
    }

    func testUndoSyncedAnswer() throws {
        continueAfterFailure = false
        guard let mode = ProcessInfo.processInfo.environment["DONKIE_TEST_HISTORY"] else {
            throw XCTSkip("Requires the isolated three-card sync fixture.")
        }
        let app = XCUIApplication()
        app.launch()
        let entry = app.buttons.containing(.staticText, identifier: "Sync verification").firstMatch
        let search = app.searchFields.firstMatch
        if !search.isHittable { app.swipeDown() }
        search.tap()
        search.typeText("Sync verification")
        XCTAssertTrue(entry.waitForExistence(timeout: 20))
        entry.tap()
        let undo = app.buttons["Undo last answer"]
        let show = app.buttons["Show answer"]
        if mode == "undoMac" {
            let ready = XCTNSPredicateExpectation(predicate: NSPredicate(format: "enabled == true"), object: undo)
            XCTAssertEqual(XCTWaiter.wait(for: [ready], timeout: 30), .completed)
            undo.tap()
        }
        XCTAssertTrue(app.webViews.staticTexts["Sync card 1"].waitForExistence(timeout: 15))
        XCTAssertTrue(show.exists)
        XCTAssertFalse(app.alerts.firstMatch.exists)
        if mode == "gradeOnPhone" {
            tapCard(app, right: true)
            XCTAssertTrue(app.webViews.staticTexts["Sync answer 1"].waitForExistence(timeout: 8))
            tapCard(app, right: false)
            XCTAssertTrue(show.waitForExistence(timeout: 10))
        }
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

    private func checkStudyFooter(_ app: XCUIApplication) {
        let show = app.buttons["Show answer"]
        let counts = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@", "New ", "Done ")).firstMatch
        let pass = app.staticTexts["Pass 1"]
        XCTAssertTrue(show.waitForExistence(timeout: 8))
        let front = show.frame
        XCTAssertGreaterThanOrEqual(counts.frame.minY, front.maxY - 0.5)
        show.tap()
        let wrong = app.buttons["Wrong"], right = app.buttons["Right"]
        XCTAssertTrue(right.waitForExistence(timeout: 8))
        XCTAssertEqual(wrong.frame.minY, front.minY, accuracy: 0.5)
        XCTAssertEqual(right.frame.minY, front.minY, accuracy: 0.5)
        XCTAssertGreaterThanOrEqual(counts.frame.minY, right.frame.maxY - 0.5)
        XCTAssertLessThan(counts.frame.minY - right.frame.maxY, 8)
        XCTAssertGreaterThan(pass.frame.minX, counts.frame.maxX)
        XCTAssertEqual(pass.frame.midY, counts.frame.midY, accuracy: 1)
        XCTAssertLessThanOrEqual(pass.frame.maxY, app.frame.maxY)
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
        checkStudyFooter(app)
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
            if level == 2 { checkStudyFooter(app) }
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

    private func makeDeck(title: String? = nil, firstQuestion: String = "Card 1") throws -> URL {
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
        INSERT INTO cards VALUES (0,0,'\(firstQuestion.replacingOccurrences(of: "'", with: "''"))','Answer 1'),(1,0,'Card 2','Answer 2'),(2,0,'Card 3','Answer 3');
        """
        guard sqlite3_exec(db, sql, nil, nil, nil) == SQLITE_OK else { throw CocoaError(.fileWriteUnknown) }
        return url
    }
}
