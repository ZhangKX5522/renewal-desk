import Foundation

enum RuntimeBootstrap {
    static func ensure() throws {
        guard let script = Bundle.main.url(forResource: "install_runtime", withExtension: "py") else {
            throw NSError(domain: "SignWatch", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "缺少后台组件，请重新安装续签台。"])
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", script.path]
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        try process.run()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let detail = String(decoding: data, as: UTF8.self)
            throw NSError(domain: "SignWatch", code: 2,
                          userInfo: [NSLocalizedDescriptionKey: "后台初始化失败。\n" + String(detail.suffix(1000))])
        }
    }
}
