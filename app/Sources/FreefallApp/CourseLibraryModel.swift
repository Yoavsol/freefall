import AppKit
import FreefallClient
import FreefallCore
import UniformTypeIdentifiers

/// Settings > Privacy's course library: runs the brain's `library --json` with
/// its own Python, off the main thread, and keeps what it answered. The brain
/// reads the files and stores their text; this only chooses and shows them.
final class CourseLibraryModel: ObservableObject {
    @Published private(set) var answer = CourseLibrary.Answer(ok: true, error: nil, enabled: true, docs: [])
    @Published private(set) var error: String?
    /// Files the last "Add files" refused, one line each.
    @Published private(set) var refused: [String] = []
    @Published private(set) var working = false
    private let work = DispatchQueue(label: "ai.freefall.course-library")
    private let appPath: String

    init(appPath: String = Bundle.main.bundleURL.path) {
        self.appPath = appPath
    }

    func refresh() { run(CourseLibrary.listArguments) }
    func set(_ id: String, enabled: Bool) { run(CourseLibrary.setArguments(id: id, enabled: enabled)) }
    func remove(_ id: String) { run(CourseLibrary.removeArguments(id: id)) }

    /// Asks which files, then adds them. Only the paths go to the brain, which reads them on this Mac.
    func chooseAndAdd() {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        panel.allowedContentTypes = CourseLibrary.fileExtensions.compactMap { UTType(filenameExtension: $0) }
        panel.message = "Choose PDF, text or Markdown files for the tutor. Files are read here. Matching text may be sent with your question if the model runs elsewhere."
        panel.prompt = "Add"
        guard panel.runModal() == .OK, !panel.urls.isEmpty else { return }
        run(CourseLibrary.addArguments(paths: panel.urls.map(\.path)), timeout: CourseLibrary.addTimeout)
    }

    private func run(_ arguments: [String], timeout: TimeInterval = 30) {
        guard !working else { return }
        guard let cmd = try? BrainLaunch.pythonCommand(
            arguments, install: BrainProcess.readInstall(), bundlePath: appPath,
            uvCandidates: BrainProcess.uvCandidates, exists: { FileManager.default.fileExists(atPath: $0) })
        else {
            error = BrainLaunch.notInstalledMessage
            return
        }
        working = true
        let runner = UpdateCheck.Runner(command: cmd)
        work.async { [weak self] in
            let got = runner.run(arguments, timeout: timeout).flatMap(CourseLibrary.parse)
            DispatchQueue.main.async {
                guard let self else { return }
                self.working = false
                if let got {
                    self.answer = got
                    self.refused = got.errors.map(\.text)
                    // A refused file is listed on its own lines; the summary error repeats the first one.
                    self.error = got.ok || !got.errors.isEmpty ? nil : got.error
                } else {
                    self.error = "The brain did not answer. Try again in a moment."
                }
            }
        }
    }
}
