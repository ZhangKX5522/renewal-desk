import AppKit
import SwiftUI

func eventStyle(_ state: String, source: String? = nil) -> (String, String, Color) {
    switch state {
    case "discovered": return ("已自动纳管", "plus.circle", Ink.jade)
    case "untracked": return ("已取消跟踪", "minus.circle", Ink.muted)
    case "installed": return ("已安装", "iphone.gen3", Ink.jade)
    case "renewed": return ("已续签", "checkmark.seal.fill", Ink.jade)
    case "current": return ("签名有效", "checkmark.circle", Ink.jade)
    case "offline": return ("设备离线", "wifi.slash", Ink.warm)
    case "absent": return ("设备上未找到", "iphone.slash", Ink.warm)
    default: return (source == "install" ? "安装失败" : "检查失败", "exclamationmark.triangle", Ink.bad)
    }
}

struct AppArtwork: View {
    let path: String?
    let side: CGFloat

    private static let images: NSCache<NSString, NSImage> = {
        let cache = NSCache<NSString, NSImage>()
        cache.countLimit = 128
        return cache
    }()

    private var artwork: NSImage? {
        guard let path, !path.isEmpty else { return nil }
        let key = path as NSString
        if let cached = Self.images.object(forKey: key) { return cached }
        guard let image = NSImage(contentsOfFile: path), image.isValid else { return nil }
        Self.images.setObject(image, forKey: key)
        return image
    }

    var body: some View {
        Group {
            if let artwork {
                Image(nsImage: artwork).resizable().aspectRatio(contentMode: .fit)
            } else {
                ZStack { Ink.panel; Image(systemName: "app.dashed").font(.title3).foregroundStyle(Ink.muted) }
            }
        }.frame(width: side, height: side)
        .clipShape(RoundedRectangle(cornerRadius: side * 0.22, style: .continuous))
        .overlay { RoundedRectangle(cornerRadius: side * 0.22).strokeBorder(Ink.rule) }.accessibilityHidden(true)
    }
}

struct AppRow: View {
    @EnvironmentObject private var store: ConsoleStore
    let app: ManagedApp
    let now: Date
    let event: CheckEvent?
    let show: () -> Void
    var days: Double? { app.expiration.map { $0.timeIntervalSince(now) / 86400 } }
    var state: (String, String, Color) {
        if let event, ["error", "absent", "offline"].contains(event.status) { return eventStyle(event.status, source: event.source) }
        guard let days else { return ("待确认", "questionmark.circle", Ink.muted) }
        if days <= 0 { return ("已到期", "exclamationmark.circle", Ink.bad) }
        if days <= 3 { return ("续签期", "hourglass", Ink.warm) }
        return ("有效", "checkmark.circle", Ink.jade)
    }
    var body: some View {
        HStack(spacing: 12) {
            Button(action: show) {
                HStack(spacing: 11) {
                    AppArtwork(path: app.icon_path, side: 36)
                    VStack(alignment: .leading, spacing: 3) {
                        Text(app.name).font(.headline).foregroundStyle(Ink.text).lineLimit(1)
                        Text("v\(app.version) · \(app.build)").font(.caption.monospacedDigit()).foregroundStyle(Ink.muted)
                    }
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).help("查看 \(app.name) 的签名信息")
            Spacer(minLength: 0)
            VStack(alignment: .trailing, spacing: 5) {
                Label(state.0, systemImage: state.1).foregroundStyle(state.2).font(.caption.weight(.medium))
                Text(app.expiration == nil ? "有效期待确认" : Clock.label(app.expiration) + " 到期")
                    .font(.caption.monospacedDigit()).foregroundStyle(Ink.muted)
            }
            MiniReserve(days: days, color: state.2)
            Button("续签") { store.renew(app) }.controlSize(.regular)
                .disabled(store.busy).accessibilityLabel("手动续签 \(app.name)").accessibilityIdentifier("renew." + app.id)
        }.padding(.vertical, 13)
    }
}

struct MiniReserve: View {
    let days: Double?
    let color: Color
    var body: some View {
        let dayCount = max(0, min(7, days ?? 0))
        let value = dayCount / 7
        ZStack {
            Circle().stroke(Ink.rule, lineWidth: 2.5)
            Circle().trim(from: 0, to: value).stroke(color, style: StrokeStyle(lineWidth: 2.5, lineCap: .round)).rotationEffect(.degrees(-90))
            Text(days.map { String(max(0, Int(ceil($0)))) } ?? "–").font(.system(size: 9,weight:.medium,design:.monospaced))
        }.frame(width: 26,height: 26).accessibilityLabel(days.map { "剩余约 \(max(0, Int(ceil($0)))) 天" } ?? "剩余时间未知")
    }
}

struct AppDetail: View {
    @Environment(\.dismiss) var dismiss
    @EnvironmentObject private var store: ConsoleStore
    let appID: String

    var body: some View {
        if let app = store.snapshot?.apps.first(where: { $0.id == appID }) {
            content(app)
        }
    }

    private func content(_ app: ManagedApp) -> some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) { AppArtwork(path: app.icon_path, side: 42); Text(app.name).font(.title2.bold()); Spacer() }
            Divider()
            Grid(alignment: .leading, horizontalSpacing: 20, verticalSpacing: 13) {
                detail("应用版本", "\(app.version)（\(app.build)）")
                detail("管理方式", app.signing_recipe == "profile-v1" ? "自动发现（描述文件续期）" : "完整 IPA 重签")
                if let ext = app.extensions, ext > 0 { detail("应用扩展", "\(ext) 个") }
                detail("签名到期", Clock.label(app.expiration, detail: true))
                if let source = app.expirySource { detail("有效期来源", source) }
                detail("应用标识", app.id)
                detail("开发团队", app.team)
                detail("设备标识", app.device)
            }
            HStack { Spacer(); Button("完成") { dismiss() }.keyboardShortcut(.defaultAction) }
        }.padding(26).frame(minWidth: 405).preferredColorScheme(.dark)
    }
    func detail(_ name: String, _ value: String) -> some View {
        GridRow { Text(name).foregroundStyle(.secondary); Text(value).monospacedDigit().textSelection(.enabled) }
    }
}

struct EventHistory: View {
    let events: [CheckEvent]
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                if events.isEmpty {
                    ContentUnavailableView("还没有检查记录", systemImage: "clock", description: Text("运行一次手动续签，或等待下一次后台检查。"))
                        .frame(maxWidth: .infinity).padding(.top, 64)
                } else {
                    ForEach(Array(events.enumerated()), id: \.offset) { _, event in
                        let style = eventStyle(event.status, source: event.source)
                        HStack(alignment: .top, spacing: 13) {
                            Image(systemName: style.1).foregroundStyle(style.2).frame(width: 18).padding(.top, 2)
                            VStack(alignment: .leading, spacing: 5) {
                                HStack { Text(event.name).font(.headline); Text(style.0).font(.caption).foregroundStyle(style.2) }
                                Text(event.message).font(.callout).foregroundStyle(Ink.muted).textSelection(.enabled)
                                if let detail = event.detail, !detail.isEmpty {
                                    DisclosureGroup("技术详情") { Text(detail).font(.caption.monospaced()).textSelection(.enabled).frame(maxWidth:.infinity,alignment:.leading) }
                                        .font(.caption).foregroundStyle(Ink.muted)
                                }
                            }
                            Spacer(minLength: 9)
                            VStack(alignment: .trailing, spacing: 4) {
                                Text(Clock.label(Clock.parse(event.date))).font(.caption.monospacedDigit())
                                Text(event.sourceLabel).font(.caption).foregroundStyle(Ink.muted)
                            }
                        }.padding(.vertical, 14)
                        Divider()
                    }
                }
            }.padding(.horizontal, 30).padding(.top, 10).padding(.bottom, 18)
        }
    }
}

struct ScheduleEditor: View {
    @EnvironmentObject var store: ConsoleStore
    let plan: Plan
    @State private var enabled: Bool
    @State private var minutes: String
    @State private var startDate: Date
    init(plan: Plan) {
        self.plan = plan
        _enabled = State(initialValue: plan.enabled)
        _minutes = State(initialValue: String(plan.minutes))
        _startDate = State(initialValue: Self.time(from: plan.start))
    }
    static func time(from string: String) -> Date {
        let pieces = string.split(separator: ":").compactMap { Int($0) }
        return Calendar.current.date(bySettingHour: pieces.first ?? 0, minute: pieces.last ?? 0, second: 0, of: Date()) ?? Date()
    }
    private var start: String {
        let parts = Calendar.current.dateComponents([.hour,.minute], from: startDate)
        return String(format:"%02d:%02d",parts.hour ?? 0,parts.minute ?? 0)
    }
    private var interval: Int? { Int(minutes.trimmingCharacters(in: .whitespaces)) }
    private var valid: Bool { (1...1440).contains(interval ?? 0) }
    private var changed: Bool { enabled != plan.enabled || interval != plan.minutes || start != plan.start }
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                HStack {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("自动检查与续签").font(.title3.weight(.semibold))
                        Text("退出续签台后，Mac 仍会按计划检查。").font(.callout).foregroundStyle(Ink.muted)
                    }
                    Spacer()
                    Toggle("启用自动续签", isOn: $enabled).labelsHidden().toggleStyle(.switch).accessibilityIdentifier("scheduleEnabled")
                }.padding(.bottom, 22)
                Divider()
                HStack {
                    Text("每天开始时间"); Spacer()
                    DatePicker("每天开始时间", selection: $startDate, displayedComponents: .hourAndMinute)
                        .labelsHidden().accessibilityIdentifier("scheduleStart")
                }.padding(.vertical, 16)
                Divider()
                HStack {
                    Text("检查间隔"); Spacer()
                    TextField("分钟", text: $minutes).textFieldStyle(.roundedBorder).frame(width: 66).multilineTextAlignment(.trailing)
                        .accessibilityLabel("检查间隔，分钟").accessibilityIdentifier("scheduleMinutes")
                    Text("分钟").foregroundStyle(Ink.muted)
                }.padding(.vertical, 16)
                if !valid { Text("请输入 1 到 1440 之间的整数。").font(.caption).foregroundStyle(Ink.warm).padding(.bottom, 10) }
                Divider()
                Label("到期前 3 天开始尝试续签。请让 Mac 保持唤醒并联网，iPhone 可通过同一 Wi-Fi 或 USB 连接。", systemImage: "info.circle")
                    .font(.callout).foregroundStyle(Ink.muted).padding(.vertical, 17).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Spacer()
                    Button("保存计划") {
                        guard let interval, valid else { return }
                        store.action(["configure","--minutes",String(interval),"--start",start,"--enabled",enabled ? "true" : "false"], label: "正在保存计划", success: "后台计划已保存。")
                    }.buttonStyle(.borderedProminent).controlSize(.large).keyboardShortcut(.defaultAction)
                    .disabled(store.busy || !valid || !changed).accessibilityIdentifier("saveSchedule")
                }.padding(.top, 8)
            }.padding(30)
        }
    }
}
