// Question: how much time remains before the first managed app expires?
// Metaphor: a calibrated reserve gauge, with a marked three-day renewal zone.
// Temperature: calm, precise; jade only for an active or healthy state.
// Stage: signatures have no geographic setting. The desktop is a flat instrument console.
import AppKit
import SwiftUI

enum Ink {
    static let base = Color(red: 0.078, green: 0.091, blue: 0.105)
    static let rail = Color(red: 0.064, green: 0.076, blue: 0.087)
    static let panel = Color(red: 0.109, green: 0.127, blue: 0.14)
    static let jade = Color(red: 0.54, green: 0.91, blue: 0.74)
    static let warm = Color(red: 0.99, green: 0.77, blue: 0.46)
    static let bad = Color(red: 1, green: 0.62, blue: 0.59)
    static let text = Color(red: 0.93, green: 0.95, blue: 0.95)
    static let muted = Color(red: 0.64, green: 0.69, blue: 0.71)
    static let rule = Color.white.opacity(0.10)
}

enum Page: String, CaseIterable, Identifiable {
    case overview = "签名总览", history = "检查记录", schedule = "后台计划"
    var id: Self { self }
    var glyph: String {
        switch self { case .overview: return "gauge.with.dots.needle.67percent"; case .history: return "clock.arrow.circlepath"; case .schedule: return "calendar.badge.clock" }
    }
}

@main
struct SignWatchApp: App {
    @StateObject private var store = ConsoleStore()
    var body: some Scene {
        Window("续签台", id: "console") {
            Dashboard().environmentObject(store).preferredColorScheme(.dark).tint(Ink.jade)
        }
        .defaultSize(width: 980, height: 660)
        .windowStyle(.hiddenTitleBar)
        .commands {
            CommandGroup(replacing: .appSettings) {
                Button("后台计划…") { store.page = .schedule }.keyboardShortcut(",", modifiers: .command)
            }
            CommandMenu("续签") {
                Button("刷新应用列表") { store.refresh() }.keyboardShortcut("r").disabled(store.busy)
                Button("手动续签全部") { store.renew() }
                    .keyboardShortcut("r", modifiers: [.command, .shift])
                    .disabled(store.busy || store.snapshot?.apps.isEmpty != false)
                Button("安装 IPA…") { store.chooseIPA() }.keyboardShortcut("o").disabled(store.busy)
                Divider()
                ForEach(Page.allCases) { page in Button(page.rawValue) { store.page = page } }
            }
        }
    }
}

struct Dashboard: View {
    @EnvironmentObject private var store: ConsoleStore
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.scenePhase) private var scenePhase
    var body: some View {
        HStack(spacing: 0) {
            rail
            Rectangle().fill(Ink.rule).frame(width: 1)
            VStack(alignment: .leading, spacing: 0) {
                HStack {
                    Text(store.page.rawValue).font(.system(size: 25, weight: .semibold))
                    Spacer(minLength: 8)
                    if store.page == .overview {
                        Button { store.refresh() } label: {
                            Label("刷新", systemImage: "arrow.clockwise")
                        }
                        .buttonStyle(.bordered).controlSize(.large)
                        .help("核对 iPhone 的应用列表：自动发现同团队签名应用，并取消跟踪已卸载的应用（⌘R）。")
                        .accessibilityIdentifier("refreshApps")
                        .disabled(store.busy)
                        Button { store.renew() } label: {
                            Label("手动续签全部", systemImage: "signature").fontWeight(.semibold)
                        }
                        .buttonStyle(.borderedProminent).controlSize(.large)
                        .accessibilityIdentifier("renewAll")
                        .disabled(store.busy || store.snapshot?.apps.isEmpty != false)
                    }
                }.padding(.horizontal, 30).padding(.top, 24).padding(.bottom, 21)
                Divider()
                if let snapshot = store.snapshot {
                    switch store.page {
                    case .overview:
                        ScrollView {
                            Overview(data: snapshot, now: .now, showDetails: { store.sheet = .details($0.id) })
                                .padding(28)
                        }
                    case .history: EventHistory(events: snapshot.events)
                    case .schedule: ScheduleEditor(plan: snapshot.schedule)
                    }
                } else {
                    VStack(spacing: 12) {
                        if store.error == nil { ProgressView().controlSize(.small); Text("正在读取签名状态…") }
                        else { Image(systemName: "exclamationmark.circle"); Text("无法载入续签服务"); Button("重试") { Task { await store.read() } } }
                    }.foregroundStyle(Ink.muted).frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                Spacer(minLength: 0)
                if store.page == .overview, let latest = store.snapshot?.events.first {
                    Divider()
                    Button { store.page = .history } label: {
                        HStack(spacing: 10) {
                            Image(systemName: "clock.arrow.circlepath")
                            Text(latest.source == "device" ? "设备同步" : (latest.source == "install" ? "最近安装" : "最近检查")).fontWeight(.medium)
                            Text(latest.name + " · " + eventStyle(latest.status, source: latest.source).0)
                            Spacer()
                            Text(Clock.label(Clock.parse(latest.date))).monospacedDigit()
                            Image(systemName: "chevron.right").font(.caption2)
                        }.font(.caption).foregroundStyle(Ink.muted).padding(.horizontal, 28).frame(height: 38).contentShape(Rectangle())
                    }.buttonStyle(.plain).help("查看检查记录")
                }
                if store.operation != nil || store.error != nil || store.notice != nil {
                    HStack(spacing: 10) {
                        if store.operation != nil { ProgressView().controlSize(.small) }
                        else { Image(systemName: store.error != nil ? "exclamationmark.triangle.fill" : "info.circle").foregroundStyle(store.error != nil ? Ink.warm : Ink.muted) }
                        Text(store.operation ?? store.error ?? store.notice ?? "").font(.callout).textSelection(.enabled)
                        Spacer(minLength: 10)
                        if store.operation == nil {
                            Button { store.error = nil; store.notice = nil } label: { Image(systemName:"xmark") }
                                .buttonStyle(.plain).accessibilityLabel("关闭消息")
                        }
                    }.padding(.vertical, 10).padding(.horizontal, 24).background(Ink.panel)
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity).background(Ink.base)
        }
        .foregroundStyle(Ink.text)
        .frame(minWidth: 800, minHeight: 565)
        .onOpenURL { store.openIPA($0) }
        .dropDestination(for: URL.self) { urls, _ in
            guard urls.count == 1, let url = urls.first, url.pathExtension.lowercased() == "ipa" else { return false }
            store.openIPA(url)
            return true
        }
        .sheet(item: $store.sheet) { item in
            switch item {
            case .details(let id): AppDetail(appID: id).environmentObject(store)
            case .ipa(let file): IPAReview(file: file).environmentObject(store)
            }
        }
        .task { await store.read() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task { await store.read() }
            }
        }
    }
    private var rail: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                ZStack {
                    RoundedRectangle(cornerRadius: 11).fill(Ink.jade.opacity(0.12))
                    Image(systemName: "seal").font(.system(size: 26, weight: .light))
                    Image(systemName: "clock.fill").font(.system(size: 12, weight: .semibold))
                }.foregroundStyle(Ink.jade).frame(width: 39, height: 39).accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 1) {
                    Text("续签台").font(.system(size: 17, weight: .semibold))
                    Text("SignWatch").font(.system(size: 10, weight: .medium, design: .monospaced)).foregroundStyle(Ink.muted)
                }
            }.padding(.leading, 8).padding(.bottom, 36)
            ForEach(Page.allCases) { item in
                Button {
                    if reduceMotion { store.page = item } else { withAnimation(.spring(duration: 0.24)) { store.page = item } }
                } label: {
                    HStack(spacing: 11) {
                        Image(systemName: item.glyph).font(.system(size: 14)).frame(width: 19)
                        Text(item.rawValue).font(.system(size: 13, weight: item == store.page ? .semibold : .regular))
                        Spacer()
                    }.padding(.horizontal, 12).frame(height: 38).contentShape(Rectangle())
                    .foregroundStyle(item == store.page ? Ink.jade : Ink.muted)
                    .background(RoundedRectangle(cornerRadius: 8).fill(item == store.page ? Ink.jade.opacity(0.10) : .clear))
                }.buttonStyle(.plain).padding(.bottom, 3).accessibilityAddTraits(store.page == item ? .isSelected : [])
            }
            Spacer(minLength: 36)
            if let data = store.snapshot {
                Rectangle().fill(Ink.rule).frame(height: 1)
                let ready = data.background_loaded && data.schedule.enabled
                let label = !data.schedule.enabled ? "定时检查已暂停" : (data.background_loaded ? "后台服务已就绪" : "后台服务未载入")
                HStack(spacing: 8) {
                    Circle().fill(ready ? Ink.jade : Ink.warm).frame(width: 7, height: 7)
                    Text(data.running ? "上次读取时正在检查" : label).font(.callout.weight(.medium))
                }.padding(.top, 16)
                if ready, let date = Clock.parse(data.schedule.next_check) {
                    Text("下次检查").font(.caption).foregroundStyle(Ink.muted).padding(.top, 8)
                    Text(Clock.label(date)).font(.caption.monospacedDigit()).foregroundStyle(Ink.muted).padding(.top, 2)
                }
            }
        }.padding(.horizontal, 15).padding(.top, 35).padding(.bottom, 20)
        .frame(width: 170).frame(maxHeight: .infinity).background(Ink.rail)
    }
}

struct Overview: View {
    @EnvironmentObject private var store: ConsoleStore
    let data: Snapshot
    let now: Date
    let showDetails: (ManagedApp) -> Void
    private var sorted: [ManagedApp] { data.apps.sorted { ($0.expiration ?? .distantFuture, $0.name) < ($1.expiration ?? .distantFuture, $1.name) } }
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let first = sorted.first, let expiry = first.expiration {
                ReserveHero(app: first, until: expiry.timeIntervalSince(now))
            }
            HStack(spacing: 8) {
                Text("管理中的应用").font(.headline)
                Text("\(data.apps.count)").font(.caption.monospacedDigit()).foregroundStyle(Ink.muted)
                Spacer()
                Button { store.chooseIPA() } label: { Label("安装 IPA", systemImage: "plus") }
                    .accessibilityIdentifier("importIPA").disabled(store.busy)
            }.padding(.top, sorted.first?.expiration == nil ? 0 : 24).padding(.bottom, 12)
            if sorted.isEmpty { Text("选择一个 IPA 安装，或点击右上角「刷新」自动探测 iPhone 上的同团队应用。").foregroundStyle(Ink.muted).padding(.vertical, 20) }
            ForEach(sorted) { app in
                Divider()
                AppRow(app: app, now: now, event: data.events.first { $0.app_id == app.id }, show: { showDetails(app) })
            }
            Divider()
        }
    }
}

struct ReserveHero: View {
    let app: ManagedApp
    let until: TimeInterval
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    private var hours: Int { max(0, Int(until / 3600)) }
    private var tone: Color { until <= 0 ? Ink.bad : (until < 3 * 86400 ? Ink.warm : Ink.jade) }
    var body: some View {
        HStack(alignment: .center, spacing: 0) {
            VStack(alignment: .leading, spacing: 0) {
                Label("距离最早到期", systemImage: "hourglass").font(.subheadline.weight(.medium))
                    .foregroundStyle(Ink.muted).padding(.bottom, 6)
                HStack(alignment: .firstTextBaseline, spacing: 4) {
                    Text(until <= 0 ? "已到期" : "\(hours >= 24 ? hours / 24 : (hours > 0 ? hours : max(0, Int(until/60))))")
                        .font(.system(size: until <= 0 ? 44 : 69, weight: .semibold, design: .rounded))
                        .contentTransition(.numericText()).monospacedDigit()
                    if until > 0 {
                        Text(hours >= 24 ? "天" : (hours > 0 ? "小时" : "分钟")).font(.title3.weight(.medium)).foregroundStyle(Ink.muted)
                        if hours >= 24 {
                            Text("\(hours % 24)").font(.system(size: 31, weight: .medium, design: .rounded)).monospacedDigit().padding(.leading, 6)
                            Text("小时").font(.body).foregroundStyle(Ink.muted)
                        }
                    }
                }.animation(reduceMotion ? nil : .spring(duration: 0.35), value: hours)
                Text(app.name).font(.headline).lineLimit(1).padding(.top, 8)
                Text(Clock.label(app.expiration, detail: true) + " 到期").font(.callout.monospacedDigit()).foregroundStyle(Ink.muted).padding(.top, 4)
            }.accessibilityElement(children: .combine)
            Spacer(minLength: 12)
            ReserveDial(days: until / 86400, tone: tone).frame(width: 178, height: 155)
        }
        .padding(.horizontal, 25).padding(.vertical, 18)
        .background(RoundedRectangle(cornerRadius: 16).fill(LinearGradient(colors: [Ink.panel, tone.opacity(0.075)],startPoint:.leading,endPoint:.trailing)))
        .overlay(RoundedRectangle(cornerRadius: 16).strokeBorder(Ink.rule))
    }
}

struct ReserveDial: View {
    let days: Double, tone: Color
    var body: some View {
        Canvas { ctx, size in
            let scale = max(7, ceil(days / 7) * 7)
            let c = CGPoint(x: size.width / 2, y: size.height * 0.55)
            let r = min(size.width / 2 - 7, size.height * 0.47)
            func point(_ fraction: Double, _ radius: CGFloat) -> CGPoint {
                let a = (143 + fraction * 254) * Double.pi / 180
                return CGPoint(x: c.x + radius * cos(a), y: c.y + radius * sin(a))
            }
            func segment(_ a: CGPoint, _ b: CGPoint, color: Color, width: CGFloat) {
                var p = Path(); p.move(to:a); p.addLine(to:b)
                ctx.stroke(p, with:.color(color), style:StrokeStyle(lineWidth:width,lineCap:.round))
            }
            func arc(_ radius: CGFloat, _ end: Double, _ color: Color, _ width: CGFloat) {
                var path = Path()
                path.addArc(center:c, radius:radius, startAngle:.degrees(143), endAngle:.degrees(143 + 254 * end), clockwise:false)
                ctx.stroke(path,with:.color(color),style:StrokeStyle(lineWidth:width,lineCap:.round))
            }
            arc(r - 3, 1, Ink.rule, 2)
            arc(r - 3, 3 / scale, Ink.warm.opacity(0.85), 2)
            let value = min(1, max(0, days / scale))
            for i in 0...56 {
                let f = Double(i) / 56
                let major = i % 8 == 0
                segment(point(f,r - 9),point(f,r - (major ? 20 : 15)),color: f <= value ? tone.opacity(major ? 1 : 0.52) : Ink.muted.opacity(0.35),width:major ? 1.9 : 1)
            }
            for step in [0, 3, 7] {
                let text = String(format:"%.0f",scale * Double(step) / 7)
                ctx.draw(Text(text).font(.system(size: 9, weight: .medium, design:.monospaced)).foregroundStyle(Ink.muted),
                         at:point(Double(step)/7,r-30))
            }
            segment(point(value,-8),point(value,r-22),color:tone,width:2.6)
            ctx.fill(Path(ellipseIn:CGRect(x:c.x-4,y:c.y-4,width:8,height:8)),with:.color(tone))
            ctx.draw(Text("剩余天数").font(.system(size: 10, weight:.medium)).foregroundStyle(Ink.muted),at:CGPoint(x:c.x,y:c.y+27))
        }.accessibilityLabel("签名剩余约 \(max(0, Int(ceil(days)))) 天，进入最后三天后开始自动续签。")
    }
}
