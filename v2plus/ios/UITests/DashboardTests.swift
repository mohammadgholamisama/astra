import XCTest

final class DashboardTests: XCTestCase {
    @MainActor func testDashboard() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launch()
        func tap(_ id: String) {
            let button = app.buttons[id].firstMatch
            XCTAssertTrue(button.waitForExistence(timeout: 30))
            XCTAssertTrue(button.isHittable)
            button.tap()
        }
        tap("addConfigFab")
        tap("closeImport")
        tap("tabSettings")
        tap("navigateBack")
        guard app.buttons["routeCard"].firstMatch.waitForExistence(timeout: 4) else {
            throw XCTSkip("Requires an imported subscription")
        }
        tap("searchPlaceholder")
        XCTAssertTrue(app.textFields["routeSearch"].waitForExistence(timeout: 5))
        tap("searchPlaceholder")
        tap("routeCard")
        tap("pingAll")
        XCTAssertTrue(app.staticTexts["testProgress"].waitForExistence(timeout: 5))
        tap("pingAll")
    }
}

extension DashboardTests {
    @MainActor func testLanguageDirections() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["-privacyV2", "YES", "-onLaunch", "NO"]
        app.launch()
        let settings = app.buttons["tabSettings"].firstMatch
        XCTAssertTrue(settings.waitForExistence(timeout: 45))
        settings.tap()
        let back = app.buttons["navigateBack"].firstMatch
        XCTAssertTrue(back.waitForExistence(timeout: 20))
        let initial = app.buttons["language-0"].firstMatch
        XCTAssertTrue(initial.waitForExistence(timeout: 15))
        for index in [1, 2, 3, 4, 0] {
            let item = app.buttons["language-\(index)"].firstMatch
            XCTAssertTrue(item.waitForExistence(timeout: 10))
            if !item.isHittable { app.swipeUp() }
            item.tap()
            let rtl = index == 0 || index == 2
            let side = NSPredicate { _, _ in
                (back.frame.midX > app.frame.midX) == rtl
            }
            let changed = XCTNSPredicateExpectation(predicate: side, object: back)
            XCTAssertEqual(XCTWaiter.wait(for: [changed], timeout: 8), .completed)
        }
        back.tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
        XCTAssertLessThan(settings.frame.midX, app.frame.midX)
    }
}

extension DashboardTests {
    @MainActor func testSelectionMovesToTop() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["--preview-cards"]
        app.launch()
        let rows = app.buttons.matching(identifier: "routeCard")
        XCTAssertTrue(rows.element(boundBy: 2).waitForExistence(timeout: 45))
        let third = rows.element(boundBy: 2)
        XCTAssertTrue(third.label.contains("Amsterdam"))
        third.tap()
        let first = rows.element(boundBy: 0)
        let moved = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS %@", "Amsterdam"), object: first)
        XCTAssertEqual(XCTWaiter.wait(for: [moved], timeout: 8), .completed)
    }
}

extension DashboardTests {
    @MainActor func testSimulatorProxyConnection() throws {
        #if targetEnvironment(simulator)
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["-privacyV2", "YES", "-onLaunch", "NO", "-autoPing", "NO",
                               "-reports", "NO", "-language", "1", "-proxyOnly", "NO"]
        app.launch()
        let row = app.buttons["routeCard"].firstMatch
        guard row.waitForExistence(timeout: 45) else {
            throw XCTSkip("Requires an imported subscription or configuration")
        }
        let power = app.buttons["connectionPower"]
        XCTAssertTrue(power.isEnabled)
        power.tap()
        XCTAssertTrue(app.staticTexts["Proxy active"].waitForExistence(timeout: 15))
        XCTAssertEqual(power.label, "Disconnect")
        power.tap()
        XCTAssertTrue(app.staticTexts["OFF"].waitForExistence(timeout: 10))
        XCTAssertEqual(power.label, "Connect")
        #else
        throw XCTSkip("Simulator-only connection mode")
        #endif
    }
}

extension DashboardTests {
    @MainActor func testStopAndPowerDuringBatch() throws {
        #if targetEnvironment(simulator)
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["-privacyV2", "YES", "-reports", "NO", "-onLaunch", "NO", "-language", "1"]
        app.launch()
        guard app.buttons["routeCard"].firstMatch.waitForExistence(timeout: 12) else {
            throw XCTSkip("Requires a test subscription")
        }
        let ping = app.buttons["pingAll"]
        let progress = app.staticTexts["testProgress"]
        let power = app.buttons["connectionPower"]
        ping.tap()
        XCTAssertTrue(progress.waitForExistence(timeout: 5))
        XCTAssertTrue(power.isEnabled)
        ping.tap()
        XCTAssertTrue(progress.waitForNonExistence(timeout: 2))
        ping.tap()
        XCTAssertTrue(progress.waitForExistence(timeout: 5))
        power.tap()
        XCTAssertTrue(progress.waitForNonExistence(timeout: 2))
        XCTAssertTrue(app.staticTexts["Proxy active"].waitForExistence(timeout: 10))
        power.tap()
        XCTAssertTrue(app.staticTexts["OFF"].waitForExistence(timeout: 5))
        #endif
    }
}
