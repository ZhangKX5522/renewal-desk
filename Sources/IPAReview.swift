// Question: which package will be signed and what will change on my iPhone?
// Metaphor: the signature and destination fields of an installation receipt.
// Temperature: calm and explicit. Stage: a native confirmation sheet.
import SwiftUI

struct IPAReview: View {
    @EnvironmentObject private var store: ConsoleStore
    @Environment(\.dismiss) private var dismiss
    let file: URL

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 12) {
                AppArtwork(path: store.ipaInfo?.icon_path, side: 41)
                VStack(alignment: .leading, spacing: 4) {
                    Text("安装预览").font(.title2.weight(.semibold))
                    Text(file.lastPathComponent).font(.caption).foregroundStyle(Ink.muted)
                        .lineLimit(2).truncationMode(.middle).help(file.path).textSelection(.enabled)
                }
            }.padding(22)
            Divider()
            if let info = store.ipaInfo {
                VStack(alignment: .leading, spacing: 16) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(info.name).font(.title.weight(.semibold)).lineLimit(2)
                        Text("版本 \(info.version) · 构建 \(info.build)")
                            .font(.callout.monospacedDigit()).foregroundStyle(Ink.muted)
                    }
                    Grid(alignment: .topLeading, horizontalSpacing: 20, verticalSpacing: 9) {
                        field("目标设备", info.device_name.flatMap { $0.isEmpty ? nil : $0 } ?? info.device)
                        field("安装包签名", info.signature)
                        field("签名团队", info.team, technical: true)
                        if info.source_id != info.target_id {
                            field("原始标识", info.source_id, technical: true)
                            field("安装后标识", info.target_id, technical: true)
                        } else {
                            field("应用标识", info.target_id, technical: true)
                        }
                        if info.extensions > 0 { field("应用扩展", "\(info.extensions) 个") }
                    }
                    if info.isInstallable {
                        message(info.reason.flatMap { $0.isEmpty ? nil : $0 } ?? "安装完成后将验证手机上的应用并接手续签。",
                                icon: "checkmark.seal", tone: Ink.muted)
                    } else {
                        message(info.reason.flatMap { $0.isEmpty ? nil : $0 } ?? "请确认 iPhone 已连接，然后重新预览。",
                                icon: "exclamationmark.circle", tone: Ink.warm)
                    }
                }.padding(22)
            } else if let problem = store.ipaError {
                message(problem, icon: "exclamationmark.triangle", tone: Ink.warm).padding(22)
            } else {
                HStack(spacing: 12) {
                    ProgressView().controlSize(.small)
                    Text("正在读取 IPA 并核对设备…").font(.callout)
                }.padding(24)
            }
            Divider()
            HStack(spacing: 9) {
                if store.isInstalling {
                    ProgressView().controlSize(.small)
                    Text("正在签名并安装…").font(.callout).foregroundStyle(Ink.muted)
                }
                if !store.isInstalling && store.busy {
                    Text("正在执行其他任务").font(.caption).foregroundStyle(Ink.muted)
                }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(store.isInstalling)
                if let info = store.ipaInfo, info.isInstallable {
                    Button(info.actionLabel) { store.installIPA(file) }
                        .buttonStyle(.borderedProminent).tint(Ink.jade).controlSize(.large)
                        .disabled(store.busy).accessibilityIdentifier("confirmIPAInstall")
                } else if !store.isPreviewing {
                    Button("重新预览") { store.inspectIPA(file) }.accessibilityIdentifier("retryIPAPreview")
                }
            }.padding(.horizontal, 22).padding(.vertical, 16)
        }.frame(width: 465)
        .background(Ink.base).foregroundStyle(Ink.text)
        .preferredColorScheme(.dark).interactiveDismissDisabled(store.isInstalling)
    }

    private func field(_ title: String, _ value: String, technical: Bool = false) -> some View {
        GridRow {
            Text(title).foregroundStyle(Ink.muted)
            Text(value).font(technical ? .callout.monospaced() : .callout)
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
        }.font(.callout)
    }

    private func message(_ text: String, icon: String, tone: Color) -> some View {
        Label {
            Text(text).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
        } icon: {
            Image(systemName: icon)
        }.font(.callout).foregroundStyle(tone)
    }
}
