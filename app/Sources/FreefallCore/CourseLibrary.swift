import Foundation

/// The tutor's course library: PDF and text files you choose. The brain keeps
/// them (its `library` command, src/freefall/course_library.py): it extracts the
/// text on this Mac and stores only that. Settings > Privacy lists, adds,
/// switches and removes files through that command with `--json`.
public enum CourseLibrary {
    /// The Settings subprocess can only manage the files of the brain the app starts.
    public static func canManageFromSettings(autoStart: Bool, brainURL: String) -> Bool {
        guard autoStart, let url = BrainLaunch.sessionURL(brainURL) else { return false }
        return BrainLaunch.localEndpoint(url.absoluteString) != nil
    }

    public struct Doc: Decodable, Equatable, Sendable, Identifiable {
        public var id: String
        public var name: String
        public var kind: String
        public var enabled: Bool
        public var chars: Int
        public var chunks: Int
        public var pages: Int
        public var emptyPages: Int
        /// What went wrong reading it later (a missing or damaged stored copy); "" when fine.
        public var problem: String
        /// A warning from reading it (a guessed Hebrew order, pages without text); "" when none.
        public var note: String

        enum CodingKeys: String, CodingKey {
            case id, name, kind, enabled, chars, chunks, pages, problem, note
            case emptyPages = "empty_pages"
        }

        public init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            id = try c.decode(String.self, forKey: .id)
            name = try c.decode(String.self, forKey: .name)
            kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? ""
            enabled = try c.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
            chars = try c.decodeIfPresent(Int.self, forKey: .chars) ?? 0
            chunks = try c.decodeIfPresent(Int.self, forKey: .chunks) ?? 0
            pages = try c.decodeIfPresent(Int.self, forKey: .pages) ?? 0
            emptyPages = try c.decodeIfPresent(Int.self, forKey: .emptyPages) ?? 0
            problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
            note = try c.decodeIfPresent(String.self, forKey: .note) ?? ""
        }

        public init(id: String, name: String, kind: String = "text", enabled: Bool = true, chars: Int = 0,
                    chunks: Int = 0, pages: Int = 0, emptyPages: Int = 0, problem: String = "", note: String = "") {
            self.id = id; self.name = name; self.kind = kind; self.enabled = enabled; self.chars = chars
            self.chunks = chunks; self.pages = pages; self.emptyPages = emptyPages; self.problem = problem; self.note = note
        }

        /// What Settings shows under the name: the problem first (it stops the file being used), then the warning.
        public var warning: String? {
            if !problem.isEmpty { return problem }
            return note.isEmpty ? nil : note
        }
    }

    /// One file the brain refused (unsupported, unreadable, image-only, too big, already added...).
    public struct Refusal: Decodable, Equatable, Sendable {
        public var name: String
        public var code: String
        public var error: String
        public var text: String { "\(name): \(error)" }
    }

    public struct Answer: Decodable, Equatable, Sendable {
        public var ok: Bool
        public var error: String?
        public var enabled: Bool
        public var docs: [Doc]
        public var errors: [Refusal]

        public init(ok: Bool, error: String?, enabled: Bool, docs: [Doc], errors: [Refusal] = []) {
            self.ok = ok; self.error = error; self.enabled = enabled; self.docs = docs; self.errors = errors
        }

        public init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            ok = try c.decode(Bool.self, forKey: .ok)
            error = try c.decodeIfPresent(String.self, forKey: .error)
            enabled = try c.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
            docs = try c.decodeIfPresent([Doc].self, forKey: .docs) ?? []
            errors = try c.decodeIfPresent([Refusal].self, forKey: .errors) ?? []
        }

        enum CodingKeys: String, CodingKey { case ok, error, enabled, docs, errors }

        /// Files that are on and can be searched.
        public var activeCount: Int { docs.filter { $0.enabled && $0.problem.isEmpty }.count }
    }

    /// The last JSON line of the tool's output (anything printed before it is skipped), or nil.
    public static func parse(_ output: Data) -> Answer? {
        let lines = String(decoding: output, as: UTF8.self).split(separator: "\n")
        guard let last = lines.last(where: { $0.hasPrefix("{") }) else { return nil }
        return try? JSONDecoder().decode(Answer.self, from: Data(last.utf8))
    }

    public static let module = ["-m", "freefall.cli", "library", "--json"]
    public static var listArguments: [String] { module + ["list"] }
    // "--" ends the options: a file name that starts with "-" is still a file.
    public static func addArguments(paths: [String]) -> [String] { module + ["add", "--"] + paths }
    public static func setArguments(id: String, enabled: Bool) -> [String] {
        module + [enabled ? "enable" : "disable", "--", id]
    }
    public static func removeArguments(id: String) -> [String] { module + ["remove", "--", id] }

    /// Reading a big PDF takes longer than listing.
    public static let addTimeout: TimeInterval = 180

    /// File kinds the open panel offers: PDF, plain text and Markdown.
    public static let fileExtensions = ["pdf", "txt", "md", "markdown"]
}
