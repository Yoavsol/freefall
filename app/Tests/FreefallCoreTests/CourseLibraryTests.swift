import Foundation
import Testing
@testable import FreefallCore

/// Settings > Privacy's course library: the brain's `library --json` answer is read back, warnings included.
@Suite struct CourseLibraryTests {
    @Test func buildsTheLibraryCommandsWithADoubleDashBeforeNames() {
        #expect(CourseLibrary.listArguments == ["-m", "freefall.cli", "library", "--json", "list"])
        #expect(CourseLibrary.addArguments(paths: ["/a/-x.pdf", "/b/n.md"])
            == ["-m", "freefall.cli", "library", "--json", "add", "--", "/a/-x.pdf", "/b/n.md"])
        #expect(CourseLibrary.setArguments(id: "ab12", enabled: false) == ["-m", "freefall.cli", "library", "--json", "disable", "--", "ab12"])
        #expect(CourseLibrary.setArguments(id: "ab12", enabled: true).contains("enable"))
        #expect(CourseLibrary.removeArguments(id: "-x") == ["-m", "freefall.cli", "library", "--json", "remove", "--", "-x"])
    }

    @Test func readsDocumentsWarningsAndRefusedFiles() throws {
        let line = #"{"ok": false, "error": "scan.pdf: scanned", "enabled": true, "docs": [{"id": "a1", "name": "week1.pdf", "kind": "pdf", "enabled": true, "chars": 900, "chunks": 2, "pages": 3, "empty_pages": 1, "problem": "", "note": "1 of 3 pages have no text"}, {"id": "b2", "name": "notes.md", "kind": "markdown", "enabled": false, "chars": 50, "chunks": 1, "pages": 0, "empty_pages": 0, "problem": "its stored text is damaged", "note": ""}], "errors": [{"path": "/x/scan.pdf", "name": "scan.pdf", "code": "no_text", "error": "no text; scanned pages need OCR"}]}"#
        let json = "warning printed first\n" + line  // the command prints one JSON line, maybe after a warning
        let answer = try #require(CourseLibrary.parse(Data(json.utf8)))
        #expect(answer.docs.map(\.name) == ["week1.pdf", "notes.md"])
        #expect(answer.docs[0].warning == "1 of 3 pages have no text")
        #expect(answer.docs[1].warning == "its stored text is damaged")  // a problem outranks a note
        #expect(answer.errors.map(\.text) == ["scan.pdf: no text; scanned pages need OCR"])
        #expect(answer.activeCount == 1)  // one is off, the other is damaged: neither is searched
    }

    @Test func aDocumentWithoutWarningsHasNone() throws {
        let answer = try #require(CourseLibrary.parse(Data(#"{"ok": true, "docs": [{"id": "a", "name": "n.txt"}]}"#.utf8)))
        #expect(answer.docs[0].warning == nil && answer.docs[0].enabled && answer.enabled)
        #expect(CourseLibrary.parse(Data("not json".utf8)) == nil)
    }

    @Test func onlyAppManagedLocalBrainsHaveSettingsControls() {
        #expect(CourseLibrary.canManageFromSettings(autoStart: true, brainURL: " ws://127.0.0.1:8765/ws "))
        #expect(!CourseLibrary.canManageFromSettings(autoStart: false, brainURL: "ws://localhost:8765/ws"))
        #expect(!CourseLibrary.canManageFromSettings(autoStart: true, brainURL: "wss://brain.example.test/ws"))
        #expect(!CourseLibrary.canManageFromSettings(autoStart: true, brainURL: "https://localhost:8765"))
    }

    @Test func disclosureDoesNotAssumeTheModelRunsHere() {
        let unknown = Disclosure.courseLibraryLine(recipient: nil)
        #expect(unknown.contains("may run elsewhere") && unknown.contains("short file"))
        let remote = Disclosure.courseLibraryLine(recipient: "Anthropic")
        #expect(remote.contains("Anthropic") && remote.contains("3,000") && remote.contains("Original course files"))
    }

    // Opt in with a test bundle whose Python resolves the working-tree source.
    // Never falls back to the installed Freefall app or uses its data folder.
    @Test(.enabled(if: ProcessInfo.processInfo.environment["FREEFALL_COURSE_TEST_BUNDLE"] != nil))
    func settingsCommandsRoundTripWithSourcePython() throws {
        let bundle = try #require(ProcessInfo.processInfo.environment["FREEFALL_COURSE_TEST_BUNDLE"])
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("FreefallCourseTest-" + UUID().uuidString)
        try fm.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: root) }
        let env = ["HOME": root.path, "FREEFALL_DATA_DIR": root.appendingPathComponent("data").path,
                   "PATH": "/usr/bin:/bin", "TMPDIR": root.path]
        let good = root.appendingPathComponent("-synthetic.md")
        let bad = root.appendingPathComponent("unsupported.bin")
        let sample = "# Fibonacci\n\nThe sequence begins with two initial terms."
        try sample.write(to: good, atomically: true, encoding: .utf8)
        try Data([0, 1, 2]).write(to: bad)

        func run(_ arguments: [String]) throws -> CourseLibrary.Answer {
            let command = try BrainLaunch.pythonCommand(arguments, install: nil, bundlePath: bundle,
                                                        uvCandidates: [], exists: fm.fileExists(atPath:))
            #expect(command.bundled)
            let runner = UpdateCheck.Runner(command: command, environment: env)
            let output = try #require(runner.run(arguments, timeout: 15))
            return try #require(CourseLibrary.parse(output))
        }
        #expect(try run(CourseLibrary.listArguments).docs.isEmpty)
        let result = try run(CourseLibrary.addArguments(paths: [good.path, bad.path]))
        #expect(!result.ok && result.errors.count == 1 && result.errors.first?.name == bad.lastPathComponent)
        let added = try #require(result.docs.first)
        #expect(added.name == good.lastPathComponent && result.activeCount == 1)
        #expect(try run(CourseLibrary.setArguments(id: added.id, enabled: false)).activeCount == 0)
        #expect(try run(CourseLibrary.listArguments).docs.first?.enabled == false)
        #expect(try run(CourseLibrary.setArguments(id: added.id, enabled: true)).activeCount == 1)
        #expect(try run(CourseLibrary.removeArguments(id: added.id)).docs.isEmpty)
        #expect(try String(contentsOf: good, encoding: .utf8) == sample)
    }
}
