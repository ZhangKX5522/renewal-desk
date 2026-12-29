import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

struct ManagedApp: Decodable, Identifiable {
    let id, name, version, build, team, device: String
    let expires, expirySource, icon_path, signing_recipe: String?
    let extensions: Int?
    var expiration: Date? { Clock.parse(expires) }
}

struct Plan: Decodable, Equatable {
    let enabled: Bool
    let minutes: Int
    let start: String
    let next_check: String?
}

struct CheckEvent: Decodable {
    let date, app_id, name, status, message, source: String
    let detail: String?

    var sourceLabel: String {
        switch source {
        case "install": return "安装 IPA"
        case "manual": return "手动执行"
        case "automatic": return "定时执行"
        case "device": return "设备同步"
        default: return source
        }
    }
}

struct IPAPreview: Decodable {
    let name, version, build, source_id, target_id, device, team, signature, sha256, action: String
    let device_name, icon_path: String?
    let can_install: Bool
    let reason: String?
    let extensions: Int
    let token: String?

    var actionLabel: String {
        switch action {
        case "install": return "签名并安装"
        case "update": return "签名并更新"
        case "reinstall": return "签名并重新安装"
        default: return "暂时无法安装"
        }
    }
    var isInstallable: Bool {
        can_install && ["install", "update", "reinstall"].contains(action) && token?.isEmpty == false
    }
}

struct PreviewResponse: Decodable { let preview: IPAPreview }

enum ConsoleSheet: Identifiable {
    case details(String)
    case ipa(URL)

    var id: String {
        switch self {
        case .details(let id): return "app:" + id
        case .ipa(let file): return "ipa:" + file.path
        }
    }
}

struct Snapshot: Decodable {
    let apps: [ManagedApp]
    let schedule: Plan
    let events: [CheckEvent]
    let running, background_loaded: Bool
    let results: [CheckEvent]?
    let refresh_message: String?

    var manualCheckSummary: String {
        guard let results else { return "检查已完成。详情见检查记录。" }
        if results.isEmpty { return "当前没有需要检查的应用。" }
        if results.count == 1, let event = results.first {
            return event.name + " · " + (event.status == "untracked" ? "已取消跟踪" : event.message)
        }
        let outcomes = [
            (results.filter { $0.status == "untracked" }.count, "个已取消跟踪"),
            (results.filter { $0.status == "renewed" }.count, "个已续签"),
            (results.filter { $0.status == "current" }.count, "个签名有效"),
            (results.filter { ["error", "offline", "absent"].contains($0.status) }.count, "个需要关注")
        ]
        let parts = outcomes.filter { $0.0 > 0 }.map { "\($0.0) " + $0.1 }
        return (["已检查 \(results.count) 个应用"] + parts).joined(separator: "，") + "。"
    }
}

enum Clock {
    static func parse(_ iso: String?) -> Date? {
        guard let iso else { return nil }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = parser.date(from: iso) { return date }
        parser.formatOptions = [.withInternetDateTime]
        return parser.date(from: iso)
    }
    static func label(_ date: Date?, detail: Bool = false) -> String {
        guard let date else { return "尚无记录" }
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "zh_CN")
        fmt.dateFormat = detail ? "yyyy 年 M 月 d 日 HH:mm" : "M 月 d 日 HH:mm"
        return fmt.string(from: date)
    }
}

private enum Backend {
    struct Response: Decodable { let ok: Bool; let error: String? }
    struct Failure: LocalizedError {
        let reason: String
        var errorDescription: String? { reason }
    }
    private static let setup = Setup()
    private final class Setup: @unchecked Sendable {
        private let lock = NSLock()
        private var ready = false
        func ensure() throws {
            lock.lock()
            defer { lock.unlock() }
            if !ready {
                try RuntimeBootstrap.ensure()
                ready = true
            }
        }
    }
    static func call(_ arguments: [String]) throws -> Snapshot {
        try call(arguments, as: Snapshot.self)
    }
    static func call<T: Decodable>(_ arguments: [String], as type: T.Type) throws -> T {
        try setup.ensure()
        let script = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/SignWatch/Runtime/service.py")
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [script.path] + arguments
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        try process.run()
        let output = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        let decoder = JSONDecoder()
        guard let result = try? decoder.decode(Response.self, from: output) else {
            throw Failure(reason: "无法读取后台服务的响应。请检查服务是否已安装。")
        }
        guard result.ok && process.terminationStatus == 0 else {
            throw Failure(reason: result.error ?? "后台操作未完成。")
        }
        return try decoder.decode(type, from: output)
    }
}

@MainActor
final class ConsoleStore: ObservableObject {
    @Published private(set) var snapshot: Snapshot? {
        didSet {
            if case .details(let id) = sheet, let snapshot,
               !snapshot.apps.contains(where: { $0.id == id }) {
                sheet = nil
            }
        }
    }
    @Published private(set) var operation: String?
    @Published var error: String?
    @Published var notice: String?
    @Published var page: Page = .overview
    @Published var sheet: ConsoleSheet?
    @Published private(set) var ipaInfo: IPAPreview?
    @Published private(set) var ipaError: String?
    @Published private(set) var isPreviewing = false
    @Published private(set) var isInstalling = false
    private var previewRequest = UUID()
    private var connectionError: String?
    private var reading = false
    private var generation = 0
    // A cached snapshot can outlive a background check. The worker arbitrates its lock at invocation.
    var busy: Bool { operation != nil }

    func read() async {
        guard !reading && operation == nil else { return }
        reading = true
        let request = generation
        defer { reading = false }
        do {
            let data = try await Task.detached(priority: .utility) { try Backend.call(["status"]) }.value
            if request == generation {
                snapshot = data
                if self.error == connectionError { self.error = nil }
                connectionError = nil
            }
        } catch {
            if request == generation {
                connectionError = error.localizedDescription
                self.error = error.localizedDescription
            }
        }
    }
    func action(_ arguments: [String], label: String, success: String? = nil) {
        guard !busy else { return }
        generation += 1
        operation = label
        error = nil
        notice = nil
        Task {
            do {
                let data = try await Task.detached(priority: .userInitiated) { try Backend.call(arguments) }.value
                snapshot = data
                if let success { notice = success }
                else if arguments.first == "renew" { notice = data.manualCheckSummary }
                else if arguments.first == "refresh" { notice = data.refresh_message ?? "已刷新应用列表。" }
                operation = nil
            } catch {
                self.error = error.localizedDescription
                operation = nil
                await read()
            }
        }
    }
    func refresh() {
        action(["refresh"], label: "正在刷新应用列表")
    }
    func renew(_ app: ManagedApp? = nil) {
        action(["renew"] + (app.map { ["--app", $0.id] } ?? []), label: app.map { "正在检查 " + $0.name } ?? "正在检查全部应用")
    }
    func chooseIPA() {
        let panel = NSOpenPanel()
        panel.title = "选择要安装的 IPA"
        panel.prompt = "预览安装"
        panel.message = "下一步可查看安装包、签名和目标设备。"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.allowedContentTypes = [UTType(filenameExtension: "ipa") ?? .data]
        if panel.runModal() == .OK, let url = panel.url {
            openIPA(url)
        }
    }
    func openIPA(_ url: URL) {
        guard url.isFileURL, url.pathExtension.lowercased() == "ipa" else {
            error = "请选择扩展名为 .ipa 的本地安装包。"
            return
        }
        guard !isInstalling else {
            error = "请在当前安装完成后再打开下一个 IPA。"
            return
        }
        page = .overview
        sheet = .ipa(url)
        inspectIPA(url)
    }
    func inspectIPA(_ url: URL) {
        guard !isInstalling else { return }
        let request = UUID()
        previewRequest = request
        ipaInfo = nil
        ipaError = nil
        isPreviewing = true
        Task {
            do {
                let result = try await Task.detached(priority: .userInitiated) {
                    try Backend.call(["preview", url.path], as: PreviewResponse.self)
                }.value
                guard previewRequest == request else { return }
                ipaInfo = result.preview
            } catch {
                guard previewRequest == request else { return }
                ipaError = error.localizedDescription
            }
            isPreviewing = false
        }
    }
    func installIPA(_ url: URL) {
        guard case .ipa(let selected) = sheet, selected == url, !busy,
              let info = ipaInfo, info.isInstallable, let token = info.token else { return }
        generation += 1
        isInstalling = true
        operation = "正在签名并安装 " + info.name
        error = nil
        notice = nil
        ipaError = nil
        Task {
            do {
                let result = try await Task.detached(priority: .userInitiated) {
                    try Backend.call(["install", url.path, "--token", token])
                }.value
                snapshot = result
                notice = info.name + " 已在 iPhone 上验证，并已加入续签管理。"
                sheet = nil
            } catch {
                ipaError = error.localizedDescription
                ipaInfo = nil
            }
            isInstalling = false
            operation = nil
            if ipaError != nil { await read() }
        }
    }

}
