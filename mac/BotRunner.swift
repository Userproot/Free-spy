// «Запуск ботов»: включает на этом Mac любого бота из его папки и показывает, что с ним происходит.
// Собирается скриптом mac/build.sh.
import AppKit
import SwiftUI

// MARK: - Данные

struct Field: Codable, Equatable {
    enum Kind: String, Codable { case token, id, custom }

    var name: String  // имя переменной окружения, в которой бот ждёт значение
    var kind = Kind.custom
    var value = ""

    var isSecret: Bool { ["TOKEN", "KEY", "SECRET", "PASSWORD", "_URL"].contains { name.contains($0) } }

    var label: String {
        switch kind {
        case .token: "Токен бота"
        case .id: "Ваш Telegram ID"
        case .custom: name
        }
    }

    var hint: String {
        switch kind {
        case .token: "из @BotFather"
        case .id: "необязательно"
        case .custom: ""
        }
    }
}

struct Bot: Codable, Identifiable, Equatable {
    var id = UUID()
    var folder: String
    var command: String
    var fields: [Field]
    var encryptionKey: String?
    var setupFailed = false

    var url: URL { URL(fileURLWithPath: folder) }
    var name: String { url.lastPathComponent }
}

/// Узнаёт по файлам в папке, чем запускать бота и какие настройки ему нужны.
struct Project {
    let folder: URL

    func has(_ path: String) -> Bool {
        FileManager.default.fileExists(atPath: folder.appendingPathComponent(path).path)
    }

    private func text(_ path: String) -> String? {
        try? String(contentsOf: folder.appendingPathComponent(path), encoding: .utf8)
    }

    var command: String {
        if let entry = ["main.py", "bot.py", "app.py", "run.py", "__main__.py"].first(where: has) {
            if has(".venv/bin/python") { return ".venv/bin/python -u \(entry)" }
            return has("venv/bin/python") || has("requirements.txt") ? "venv/bin/python -u \(entry)" : "python3 -u \(entry)"
        }
        if let data = text("package.json")?.data(using: .utf8),
           let package = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if (package["scripts"] as? [String: Any])?["start"] != nil { return "npm start" }
            if let main = package["main"] as? String { return "node \(main)" }
        }
        if let entry = ["index.js", "bot.js", "main.js"].first(where: has) { return "node \(entry)" }
        return ""
    }

    /// Установка библиотек: выполняется перед первым запуском.
    var setup: String? {
        if has("requirements.txt") {
            let folder = has(".venv/bin/python") ? ".venv" : "venv"
            return "for p in python3.12 python3.13 python3.11 python3.14 python3; do command -v $p >/dev/null && break; done; "
                + "$p -m venv \(folder) && \(folder)/bin/pip install --disable-pip-version-check -r requirements.txt"
        }
        return has("package.json") ? "npm install" : nil
    }

    var isSetUp: Bool {
        if has("requirements.txt") { return has("venv/bin/python") || has(".venv/bin/python") }
        return !has("package.json") || has("node_modules")
    }

    private var sources: [String] {
        let manager = FileManager.default
        func list(_ url: URL) -> [URL] {
            (try? manager.contentsOfDirectory(at: url, includingPropertiesForKeys: [.isDirectoryKey, .fileSizeKey],
                                              options: .skipsHiddenFiles)) ?? []
        }
        let skipped: Set = ["venv", "node_modules", "tests", "test", "dist", "build", "downloads", "__pycache__"]
        var files: [URL] = []
        for item in list(folder) {
            let isFolder = (try? item.resourceValues(forKeys: [.isDirectoryKey]))?.isDirectory == true
            if !isFolder { files.append(item) } else if !skipped.contains(item.lastPathComponent) { files += list(item) }
        }
        return files.filter { file in
            ["py", "js", "ts", "mjs"].contains(file.pathExtension)
                && ((try? file.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? .max) < 500_000
        }
        .prefix(200).compactMap { try? String(contentsOf: $0, encoding: .utf8) }
    }

    struct Code {
        var names: [String] = []  // переменные, которые бот читает из окружения
        var usesFernet = false
        var hasTokenInside = false
    }

    func scan() -> Code {
        let patterns = [
            #"(?:getenv|environ|environ\.get|get_option|env|env\.str|env\.int)[\(\[]\s*["']([A-Z][A-Z0-9_]*)["']"#,
            #"process\.env\.([A-Z][A-Z0-9_]*)"#,
            #"(?m)^([A-Z][A-Z0-9_]*) *="#,  // только для .env.example
        ].compactMap { try? NSRegularExpression(pattern: $0) }
        var code = Code()
        let files = sources.map { ($0, patterns.prefix(2)) }
        let samples = [".env.example", ".env.sample"].compactMap(text).map { ($0, patterns.suffix(1)) }
        for (source, patterns) in files + samples {
            code.usesFernet = code.usesFernet || source.contains("Fernet")
            code.hasTokenInside = code.hasTokenInside
                || source.range(of: #"["']\d{8,}:[A-Za-z0-9_-]{35}["']"#, options: .regularExpression) != nil
            for pattern in patterns {
                for match in pattern.matches(in: source, range: NSRange(source.startIndex..., in: source)) {
                    guard let range = Range(match.range(at: 1), in: source) else { continue }
                    let name = String(source[range])
                    if !code.names.contains(name) { code.names.append(name) }
                }
            }
        }
        return code
    }

    /// С чего начинает любой бот: токен и ID владельца. Имена переменных берутся из кода бота.
    func basicFields(_ code: Code) -> [Field] {
        func known(_ options: [String]) -> String { options.first(where: code.names.contains) ?? options[0] }
        return [
            Field(name: known(["BOT_TOKEN", "TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "API_TOKEN"]), kind: .token),
            Field(name: known(["USER_ID", "ADMIN_ID", "OWNER_ID", "ADMIN_IDS", "ADMINS"]), kind: .id),
        ]
    }

    /// Файл проекта, в котором уже задано это значение. Тогда вписывать его в программе не нужно.
    func file(defining name: String) -> String? {
        [".env", "config.ini"].first { path in
            (text(path) ?? "").components(separatedBy: .newlines).contains { line in
                let parts = line.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
                guard parts.count == 2, !parts[1].isEmpty, !parts[1].hasPrefix("YOUR_") else { return false }
                return parts[0].uppercased() == name || (name == "BOT_TOKEN" && parts[0].uppercased() == "TOKEN")
            }
        }
    }
}

/// Список ботов. Внутри токены, поэтому файл доступен только владельцу.
@MainActor
final class Library: ObservableObject {
    static let folder = ProcessInfo.processInfo.environment["BOTRUNNER_HOME"].map { URL(fileURLWithPath: $0) }
        ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Bot Runner")
    private static let file = folder.appendingPathComponent("bots.json")
    /// Ключи шифрования ботов, которых убрали из списка: папка → ключ. Без ключа не прочитать сообщения, которые бот уже сохранил.
    private static let keysFile = folder.appendingPathComponent("keys.json")

    @Published private(set) var runners: [BotRunner] = []
    @Published var selected: UUID?

    init() {
        try? FileManager.default.createDirectory(
            at: Self.folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        if let data = try? Data(contentsOf: Self.file), let bots = try? JSONDecoder().decode([Bot].self, from: data) {
            runners = bots.map(makeRunner)
            selected = runners.first?.id
            return
        }
        // Список не прочитался. Откладываем файл, чтобы не записать поверх него: внутри токены и ключи шифрования.
        let broken = Self.folder.appendingPathComponent("bots.broken-\(Int(Date().timeIntervalSince1970)).json")
        try? FileManager.default.moveItem(at: Self.file, to: broken)
        if let folder = Bundle.main.object(forInfoDictionaryKey: "DefaultBot") as? String {
            add(URL(fileURLWithPath: folder))
        }
    }

    var current: BotRunner? { runners.first { $0.id == selected } }

    private func makeRunner(_ bot: Bot) -> BotRunner {
        let runner = BotRunner(bot)
        runner.onChange = { [weak self] in self?.save() }
        return runner
    }

    func add(_ folder: URL) {
        if let known = runners.first(where: { $0.bot.folder == folder.path }) {
            selected = known.id
            return
        }
        let project = Project(folder: folder)
        var bot = Bot(folder: folder.path, command: project.command, fields: project.basicFields(project.scan()))
        bot.encryptionKey = Self.keptKeys[folder.path]
        let runner = makeRunner(bot)
        runners.append(runner)
        selected = runner.id
        save()
    }

    func remove(_ runner: BotRunner) {
        guard !runner.isRunning else { return }
        if let key = runner.bot.encryptionKey {
            var keys = Self.keptKeys
            keys[runner.bot.folder] = key
            // Ключ не сохранился: бота лучше оставить в списке.
            guard Self.write(keys, to: Self.keysFile) else { return }
        }
        runners.removeAll { $0 === runner }
        selected = runners.first?.id
        save()
    }

    func save() {
        Self.write(runners.map(\.bot), to: Self.file)
    }

    private static var keptKeys: [String: String] {
        (try? Data(contentsOf: keysFile)).flatMap { try? JSONDecoder().decode([String: String].self, from: $0) } ?? [:]
    }

    @discardableResult
    private static func write(_ value: some Encodable, to file: URL) -> Bool {
        guard let data = try? JSONEncoder().encode(value), (try? data.write(to: file, options: .atomic)) != nil else { return false }
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return true
    }
}

// MARK: - Запуск

struct LogLine: Identifiable {
    let id: Int
    let time: Date
    let text: String
    let isError: Bool
}

@MainActor
final class BotRunner: ObservableObject, Identifiable {
    enum State { case off, installing, starting, on, stopping }

    @Published var bot: Bot { didSet { if bot != oldValue { onChange?() } } }
    @Published private(set) var state = State.off
    @Published private(set) var problem: String?
    @Published private(set) var username: String?
    @Published private(set) var startedAt: Date?
    @Published private(set) var events: Int?  // nil: по логу этого бота события не посчитать
    @Published private(set) var errors = 0
    @Published private(set) var lines: [LogLine] = []
    @Published private(set) var known = Known()

    /// Что нашлось в файлах бота. Хранится готовым, чтобы не перечитывать папку на каждую строку лога.
    struct Known {
        var code = Project.Code()
        var definedIn: [String: String] = [:]
        var canInstall = false
    }

    nonisolated let id: UUID
    var onChange: (() -> Void)?
    var onExit: (() -> Void)?
    private var process: Process?
    private var tail = Data()
    private var nextLine = 0
    private var namesEvents = false

    init(_ bot: Bot) {
        self.bot = bot
        id = bot.id
        stopLeftover()
        refresh()
    }

    func refresh() {
        let code = project.scan()
        var definedIn: [String: String] = [:]
        for name in Set(code.names + bot.fields.map(\.name)) { definedIn[name] = project.file(defining: name) }
        known = Known(code: code, definedIn: definedIn, canInstall: project.setup != nil)
    }

    /// Поля, которые этот бот умеет читать и которых ещё нет в окне.
    var suggestions: [String] {
        let taken = bot.fields.map(\.name) + (known.code.usesFernet ? ["ENCRYPTION_KEY"] : []) + ["HOST", "PRIVATE_MODE"]
        return known.code.names.filter { name in
            !taken.contains(name) && !["RENDER_", "RAILWAY_"].contains { name.hasPrefix($0) }
        }
    }

    func addField(_ name: String) {
        guard !bot.fields.contains(where: { $0.name == name }) else { return }
        bot.fields.append(Field(name: name))
        refresh()
    }

    var isRunning: Bool { process != nil }
    var project: Project { Project(folder: bot.url) }

    func toggle() {
        switch state {
        case .off: start()
        case .on, .starting, .installing: stop()
        case .stopping: break
        }
    }

    // MARK: Включение

    func start(reinstall: Bool = false) {
        guard state == .off else { return }
        problem = nil
        bot.command = bot.command.trimmingCharacters(in: .whitespacesAndNewlines)
        for index in bot.fields.indices {
            bot.fields[index].value = bot.fields[index].value.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        guard FileManager.default.fileExists(atPath: bot.folder) else {
            problem = "Папки \(bot.folder) больше нет. Уберите бота из списка и добавьте заново."
            return
        }
        guard !bot.command.isEmpty else {
            problem = "Не нашёл, что запускать. Впишите команду, например python3 bot.py"
            return
        }
        refresh()
        if let token = bot.fields.first(where: { $0.kind == .token }) {
            let isNeeded = known.code.names.contains(token.name) && !known.code.hasTokenInside
            if token.value.isEmpty, isNeeded, known.definedIn[token.name] == nil {
                problem = "Вставьте токен бота. Его выдаёт @BotFather, выглядит как 123456:ABC…"
                return
            }
            if !token.value.isEmpty,
               token.value.range(of: #"^\d+:[A-Za-z0-9_-]{30,}$"#, options: .regularExpression) == nil {
                problem = "Это не похоже на токен бота. Он выглядит как 123456:ABC…"
                return
            }
        }
        let needsKey = known.code.usesFernet && known.code.names.contains("ENCRYPTION_KEY")
        if needsKey, bot.encryptionKey == nil, known.definedIn["ENCRYPTION_KEY"] == nil {
            bot.encryptionKey = Self.newEncryptionKey()
        }

        lines = []
        events = nil
        namesEvents = false
        errors = 0
        username = nil
        if let setup = project.setup, reinstall || bot.setupFailed || !project.isSetUp {
            state = .installing
            note("Устанавливаю библиотеки бота. В первый раз это может занять пару минут.")
            run(setup) { [weak self] code in
                guard let self else { return }
                let cancelled = state == .stopping
                bot.setupFailed = code != 0
                if code == 0, !cancelled { launch() } else {
                    if !cancelled { problem = "Библиотеки не установились. Причина в последних строках лога." }
                    turnedOff()
                }
            }
        } else {
            launch()
        }
    }

    private func launch() {
        state = .starting
        run(bot.command) { [weak self] code in
            guard let self else { return }
            if state != .stopping, problem == nil { problem = reasonOfExit(code) }
            turnedOff()
        }
        // О готовности пишут не все боты. Если бот не упал за несколько секунд, считаем, что работает.
        let started = process
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
            if let self, started != nil, process === started { turnedOn() }
        }
    }

    private func reasonOfExit(_ code: Int32) -> String {
        guard code != 0 else { return "Бот сам завершил работу." }
        let ending = lines.suffix(15).map(\.text)
        let names = known.code.names + bot.fields.map(\.name)
        let missing = names.first { name in
            environment[name] == nil && ending.contains {
                $0.range(of: #"(Error|Exception)\b.*\b\#(name)\b"#, options: .regularExpression) != nil
            }
        }
        if let missing {
            let field = bot.fields.first { $0.name == missing }
            return field.map { "Этому боту нужно поле «\($0.label)». Заполните его и включите бота снова." }
                ?? "Этому боту нужно поле \(missing). Нажмите «Добавить поле» и заполните его."
        }
        let error = ending.last { $0.range(of: #"^[\w.]*(Error|Exception)\b"#, options: .regularExpression) != nil }
        return "Бот остановился сам" + (error.map { ": \($0.prefix(200))" } ?? ". Причина в последних строках лога.")
    }

    private func run(_ command: String, completion: @escaping @MainActor (Int32) -> Void) {
        let process = Process(), pipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = ["-f", "-c", command]
        process.currentDirectoryURL = bot.url
        process.environment = environment
        process.standardOutput = pipe
        process.standardError = pipe
        process.standardInput = FileHandle.nullDevice
        tail = Data()
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil }
            DispatchQueue.main.async { self?.receive(data) }
        }
        process.terminationHandler = { [weak self] finished in
            let code = finished.terminationStatus
            // Последние строки лога приходят чуть позже самого завершения.
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) {
                self?.process = nil
                completion(code)
            }
        }
        do { try process.run() } catch {
            problem = "Не запустилось: \(error.localizedDescription)"
            turnedOff()
            return
        }
        self.process = process
        remember(process.processIdentifier)
    }

    private var environment: [String: String] {
        var values = [
            // Программы из окна не видят PATH из терминала, а ботам нужны python, node и ffmpeg.
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": NSHomeDirectory(),
            "TMPDIR": NSTemporaryDirectory(),
            "LANG": "en_US.UTF-8",
            "PYTHONUNBUFFERED": "1",
            // Локальный бот не должен быть виден из сети и отвечать посторонним.
            "HOST": "127.0.0.1",
            "PRIVATE_MODE": "1",
        ]
        if known.definedIn["ENCRYPTION_KEY"] == nil { values["ENCRYPTION_KEY"] = bot.encryptionKey }
        for field in bot.fields where !field.value.isEmpty { values[field.name] = field.value }
        return values
    }

    private static func newEncryptionKey() -> String {
        var generator = SystemRandomNumberGenerator()
        let bytes = (0..<32).map { _ in UInt8.random(in: .min ... .max, using: &generator) }
        return Data(bytes).base64EncodedString()
            .replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_")
    }

    private func turnedOn() {
        guard state == .starting else { return }
        state = .on
        startedAt = Date()
    }

    // MARK: Выключение

    func stop() {
        guard let process, state != .stopping else { return }
        state = .stopping
        Self.signal(process.processIdentifier, SIGTERM)
        DispatchQueue.main.asyncAfter(deadline: .now() + 12) {
            if process.isRunning { Self.signal(process.processIdentifier, SIGKILL) }
        }
    }

    /// Бот мог запустить свои процессы (npm, загрузка видео), поэтому сигнал получает вся группа.
    private static func signal(_ pid: Int32, _ signal: Int32) {
        kill(getpgid(pid) == pid ? -pid : pid, signal)
    }

    private func turnedOff() {
        state = .off
        startedAt = nil
        try? FileManager.default.removeItem(at: pidFile)
        onExit?()
    }

    // MARK: Бот, оставшийся после аварийного закрытия программы

    private var pidFile: URL { Library.folder.appendingPathComponent("\(id.uuidString).pid") }

    private static func startTime(_ pid: Int32) -> String {
        let ps = Process(), pipe = Pipe()
        ps.executableURL = URL(fileURLWithPath: "/bin/ps")
        ps.arguments = ["-o", "lstart=", "-p", String(pid)]
        ps.standardOutput = pipe
        guard (try? ps.run()) != nil else { return "" }
        return String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func remember(_ pid: Int32) {
        try? "\(pid)\n\(Self.startTime(pid))".write(to: pidFile, atomically: true, encoding: .utf8)
    }

    private func stopLeftover() {
        guard let saved = try? String(contentsOf: pidFile, encoding: .utf8) else { return }
        try? FileManager.default.removeItem(at: pidFile)
        let parts = saved.components(separatedBy: "\n")
        // Номер процесса мог достаться чужой программе, поэтому сверяем и время запуска.
        guard parts.count == 2, let pid = Int32(parts[0]), !parts[1].isEmpty, Self.startTime(pid) == parts[1] else { return }
        Self.signal(pid, SIGTERM)
    }

    // MARK: Лог

    private func receive(_ data: Data) {
        tail.append(data)
        while let newline = tail.firstIndex(of: 10) {
            let line = String(decoding: tail[tail.startIndex..<newline], as: UTF8.self)
            tail.removeSubrange(tail.startIndex...newline)
            add(line)
        }
        if data.isEmpty, !tail.isEmpty {
            add(String(decoding: tail, as: UTF8.self))
            tail = Data()
        }
    }

    private func note(_ text: String, isError: Bool = false) {
        lines.append(LogLine(id: nextLine, time: Date(), text: text, isError: isError))
        nextLine += 1
        if lines.count > 1000 { lines.removeFirst(lines.count - 1000) }
    }

    private func add(_ source: String) {
        var raw = source.trimmingCharacters(in: .newlines)
        guard !raw.trimmingCharacters(in: .whitespaces).isEmpty else { return }
        for field in bot.fields where field.isSecret && field.value.count >= 8 {
            raw = raw.replacingOccurrences(of: field.value, with: "•••")
        }
        let isError = raw.range(of: #"^Traceback |^[\w.]*Error\b|\b(ERROR|CRITICAL|FATAL)\b"#, options: .regularExpression) != nil
        if raw.range(of: #"^Traceback |\b(ERROR|CRITICAL|FATAL)\b"#, options: .regularExpression) != nil { errors += 1 }

        if let match = raw.range(of: #"Run polling for bot @\w+"#, options: .regularExpression) {
            username = raw[match].components(separatedBy: "@").last
            events = 0
            turnedOn()
        }
        explain(raw)
        if raw.contains("aiogram.event"), raw.contains("Update id=") {
            events = (events ?? 0) + 1
            if namesEvents { return }  // бот уже написал об этом событии понятнее
        }
        note(readable(raw), isError: isError)
    }

    private func explain(_ raw: String) {
        if raw.contains("TelegramConflictError") || raw.contains("terminated by other getUpdates") {
            problem = "Бот с этим токеном уже работает в другом месте, например на сервере. Для проверок создайте отдельного бота в @BotFather."
        } else if raw.contains("TelegramUnauthorizedError") || raw.contains("Token is invalid") {
            problem = "Telegram не принял токен. Скопируйте его из @BotFather ещё раз."
        } else if raw.contains("ModuleNotFoundError") || raw.contains("Cannot find module") {
            problem = "Боту не хватает библиотеки. Откройте меню ⋯ и выберите «Переустановить библиотеки»."
        } else if raw.contains("address already in use") || raw.contains("EADDRINUSE") {
            problem = "Нужный боту порт занят другой программой. Закройте её или добавьте поле PORT с другим числом."
        } else if raw.contains("TelegramNetworkError") {
            problem = "Нет связи с Telegram. Проверьте интернет или VPN."
        } else if raw.contains("Connection established") {
            problem = nil
        }
    }

    private static let eventNames = [
        "message": "Сообщение боту",
        "callback_query": "Нажата кнопка в боте",
        "business_connection": "Изменилось подключение к аккаунту",
        "business_message": "Новое сообщение в чате",
        "edited_business_message": "Сообщение в чате изменили",
        "deleted_business_messages": "Сообщение в чате удалили",
    ]

    private func readable(_ raw: String) -> String {
        if let range = raw.range(of: #"Update \d+: "#, options: .regularExpression),
           let name = Self.eventNames[String(raw[range.upperBound...])] {
            namesEvents = true
            return name
        }
        return raw.replacingOccurrences(
            of: #"^(INFO|WARNING|ERROR|CRITICAL):[\w.]+:"#, with: "", options: .regularExpression)
    }

    func copyLog() {
        NSPasteboard.general.clearContents()
        let text = lines.map { "\($0.time.formatted(date: .omitted, time: .standard)) \($0.text)" }
        NSPasteboard.general.setString(text.joined(separator: "\n"), forType: .string)
    }

    func clearLog() { lines = [] }
}

// MARK: - Окно

struct ContentView: View {
    @ObservedObject var library: Library

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let runner = library.current {
                BotView(library: library, runner: runner).id(runner.id)
            } else {
                VStack(spacing: 12) {
                    Text("Добавьте папку с ботом").font(.title3)
                    Button("Выбрать папку…") { chooseFolder(library) }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .padding(20)
        .frame(minWidth: 480, minHeight: 620)
    }
}

@MainActor
private func chooseFolder(_ library: Library) {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = true
    panel.canChooseFiles = false
    panel.message = "Выберите папку, в которой лежит бот"
    panel.prompt = "Добавить"
    if panel.runModal() == .OK, let url = panel.url { library.add(url) }
}

struct BotView: View {
    @ObservedObject var library: Library
    @ObservedObject var runner: BotRunner
    @State private var showsCommand = false

    var body: some View {
        settings
        launch
        report
    }

    // Сверху: какой бот и его настройки

    private var settings: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Picker("Бот", selection: $library.selected) {
                    ForEach(library.runners) { item in
                        Text(item.bot.name).tag(Optional(item.id))
                    }
                }
                .labelsHidden()
                .accessibilityLabel("Бот")
                Button("Добавить бота…") { chooseFolder(library) }
                Menu {
                    Button("Показать папку в Finder") { NSWorkspace.shared.open(runner.bot.url) }
                    Button("Изменить команду запуска") { showsCommand.toggle() }.disabled(isBusy)
                    if runner.known.canInstall {
                        Button("Переустановить библиотеки") { runner.start(reinstall: true) }.disabled(isBusy)
                    }
                    Divider()
                    Button("Убрать бота из списка…", action: remove).disabled(isBusy)
                } label: {
                    Image(systemName: "ellipsis.circle")
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
                .accessibilityLabel("Ещё")
            }

            Grid(alignment: .leadingFirstTextBaseline, horizontalSpacing: 12, verticalSpacing: 8) {
                ForEach($runner.bot.fields, id: \.name) { $field in
                    GridRow {
                        Text(field.label).help("Бот получит это как \(field.name)")
                        HStack(spacing: 8) {
                            if field.isSecret {
                                SecureField(hint(field), text: $field.value)
                            } else {
                                TextField(hint(field), text: $field.value)
                            }
                            if field.kind == .custom {
                                Button { removeField(field.name) } label: { Image(systemName: "minus.circle") }
                                    .buttonStyle(.borderless)
                                    .help("Убрать поле")
                                    .accessibilityLabel("Убрать поле \(field.name)")
                            }
                        }
                    }
                }
                if showsCommand || runner.bot.command.isEmpty {
                    GridRow {
                        Text("Команда")
                        TextField("например, python3 bot.py", text: $runner.bot.command)
                            .font(.system(size: 12, design: .monospaced))
                    }
                }
            }
            .textFieldStyle(.roundedBorder)
            .disabled(isBusy)

            Menu {
                ForEach(runner.suggestions, id: \.self) { name in
                    Button(name) { runner.addField(name) }
                }
                if !runner.suggestions.isEmpty { Divider() }
                Button("Другое…", action: addOtherField)
            } label: {
                Label("Добавить поле", systemImage: "plus")
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .disabled(isBusy)
        }
    }

    private func removeField(_ name: String) { runner.bot.fields.removeAll { $0.name == name } }

    private var isBusy: Bool { runner.state != .off }

    private func hint(_ field: Field) -> String {
        runner.known.definedIn[field.name].map { "уже задано в \($0)" } ?? field.hint
    }

    private func addOtherField() {
        let alert = NSAlert(), input = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        alert.messageText = "Новое поле"
        alert.informativeText = "Имя переменной, которую читает бот, например DATABASE_URL."
        alert.accessoryView = input
        alert.addButton(withTitle: "Добавить")
        alert.addButton(withTitle: "Отмена")
        alert.window.initialFirstResponder = input
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let name = input.stringValue.trimmingCharacters(in: .whitespaces).uppercased()
        if name.range(of: "^[A-Z_][A-Z0-9_]*$", options: .regularExpression) != nil { runner.addField(name) }
    }

    private func remove() {
        let alert = NSAlert()
        alert.messageText = "Убрать «\(runner.bot.name)» из списка?"
        alert.informativeText = "Программа забудет токен и другие поля. Папка с ботом останется на месте"
            + (runner.bot.encryptionKey == nil ? "." : ", а ключ шифрования на этом Mac: без него не прочитать сохранённые сообщения.")
        alert.addButton(withTitle: "Убрать")
        alert.addButton(withTitle: "Отмена")
        if alert.runModal() == .alertFirstButtonReturn { library.remove(runner) }
    }

    // Посередине: кнопка

    private var launch: some View {
        VStack(alignment: .leading, spacing: 10) {
            Button(action: runner.toggle) {
                HStack(spacing: 10) {
                    if [.installing, .starting, .stopping].contains(runner.state) {
                        ProgressView().controlSize(.small)
                    } else {
                        Image(systemName: "power").fontWeight(.semibold)
                    }
                    Text(buttonTitle)
                }
            }
            .buttonStyle(PowerButtonStyle(color: buttonColor))
            .disabled(runner.state == .stopping)

            if let problem = runner.problem {
                Label(problem, systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var buttonTitle: String {
        switch runner.state {
        case .off: "Включить"
        case .installing, .starting: "Отменить запуск"
        case .on: "Выключить"
        case .stopping: "Выключаю…"
        }
    }

    private var buttonColor: Color {
        switch runner.state {
        case .off: Color(red: 0.13, green: 0.53, blue: 0.29)
        case .on: Color(red: 0.76, green: 0.20, blue: 0.18)
        case .installing, .starting, .stopping: Color(red: 0.38, green: 0.40, blue: 0.44)
        }
    }

    // Снизу: отчёт и лог

    private var report: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Circle().fill(statusColor).frame(width: 9, height: 9)
                Text(statusTitle).font(.headline)
                if let username = runner.username, runner.state == .on, let url = URL(string: "https://t.me/\(username)") {
                    Link("@\(username)", destination: url)
                }
                Spacer()
                Button("Скопировать лог", action: runner.copyLog)
                Button("Очистить", action: runner.clearLog)
            }
            .buttonStyle(.link)

            HStack(spacing: 20) {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    metric("Работает", runner.startedAt.map { uptime(context.date.timeIntervalSince($0)) } ?? "—")
                }
                if let events = runner.events { metric("Событий", "\(events)") }
                metric("Ошибок", "\(runner.errors)", color: runner.errors > 0 ? .red : .primary)
            }

            log
        }
    }

    private func metric(_ title: String, _ value: String, color: Color = .primary) -> some View {
        HStack(spacing: 5) {
            Text(title).foregroundStyle(.secondary)
            Text(value).monospacedDigit().foregroundStyle(color)
        }
    }

    private var log: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 3) {
                    ForEach(runner.lines) { line in
                        HStack(alignment: .firstTextBaseline, spacing: 8) {
                            Text(line.time, format: .dateTime.hour().minute().second()).foregroundStyle(.tertiary)
                            Text(line.text)
                                .foregroundStyle(line.isError ? Color.red : .primary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .id(line.id)
                    }
                }
                .font(.system(size: 11, design: .monospaced))
                .textSelection(.enabled)
                .padding(10)
            }
            .onReceive(runner.$lines) { lines in
                guard let last = lines.last?.id else { return }
                DispatchQueue.main.async { proxy.scrollTo(last, anchor: .bottom) }
            }
        }
        .overlay {
            if runner.lines.isEmpty { Text("Здесь появится лог бота").foregroundStyle(.secondary) }
        }
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
        .overlay { RoundedRectangle(cornerRadius: 8).strokeBorder(Color(nsColor: .separatorColor)) }
        .frame(maxHeight: .infinity)
    }

    private var statusTitle: String {
        switch runner.state {
        case .off: "Выключен"
        case .installing: "Устанавливаются библиотеки"
        case .starting: "Запускается"
        case .on: "Работает"
        case .stopping: "Выключается"
        }
    }

    private var statusColor: Color {
        switch runner.state {
        case .off: .secondary
        case .on: runner.problem == nil ? .green : .orange
        case .installing, .starting, .stopping: .yellow
        }
    }

    private func uptime(_ seconds: TimeInterval) -> String {
        let total = max(Int(seconds), 0)
        return total < 3600
            ? String(format: "%d:%02d", total / 60, total % 60)
            : String(format: "%d:%02d:%02d", total / 3600, total / 60 % 60, total % 60)
    }
}

struct PowerButtonStyle: ButtonStyle {
    let color: Color

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.title3.weight(.semibold))
            .foregroundStyle(.white)
            .frame(maxWidth: .infinity, minHeight: 52)
            .background(color, in: RoundedRectangle(cornerRadius: 12))
            .brightness(configuration.isPressed ? -0.08 : 0)
            .contentShape(Rectangle())
    }
}

// MARK: - Программа

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private let library = Library()
    private var window: NSWindow!

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.mainMenu = menu()
        window = NSWindow(
            contentRect: .zero, styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "Запуск ботов"
        window.isReleasedWhenClosed = false
        window.contentViewController = NSHostingController(rootView: ContentView(library: library))
        window.setContentSize(NSSize(width: 540, height: 700))
        window.center()
        window.setFrameAutosaveName("main")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private var running: [BotRunner] { library.runners.filter(\.isRunning) }

    // Окно можно закрыть, а боты продолжат работать: вернуть окно можно щелчком по значку в Dock.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { running.isEmpty }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        return true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !running.isEmpty else { return .terminateNow }
        for runner in running {
            runner.onExit = { [weak self] in
                if self?.running.isEmpty == true { NSApp.reply(toApplicationShouldTerminate: true) }
            }
            runner.stop()
        }
        return .terminateLater
    }

    private func menu() -> NSMenu {
        let main = NSMenu()
        func add(_ title: String, _ items: [(String, Selector, String)]) {
            let item = NSMenuItem(), submenu = NSMenu(title: title)
            for (name, action, key) in items { submenu.addItem(withTitle: name, action: action, keyEquivalent: key) }
            item.submenu = submenu
            main.addItem(item)
        }
        add("Запуск ботов", [
            ("Скрыть", #selector(NSApplication.hide(_:)), "h"),
            ("Выключить ботов и завершить", #selector(NSApplication.terminate(_:)), "q"),
        ])
        // Без этого меню в поля нельзя вставить токен через ⌘V.
        add("Правка", [
            ("Вырезать", #selector(NSText.cut(_:)), "x"),
            ("Скопировать", #selector(NSText.copy(_:)), "c"),
            ("Вставить", #selector(NSText.paste(_:)), "v"),
            ("Выбрать всё", #selector(NSText.selectAll(_:)), "a"),
        ])
        add("Окно", [
            ("Свернуть", #selector(NSWindow.performMiniaturize(_:)), "m"),
            ("Закрыть", #selector(NSWindow.performClose(_:)), "w"),
        ])
        return main
    }
}

@main
enum BotRunnerApp {
    @MainActor static func main() {
        let app = NSApplication.shared, delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }
    }
}
