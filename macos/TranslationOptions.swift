import Foundation
import CryptoKit

// 只生成 CLI 参数。Codex 与 Antigravity 使用本机登录态，官方 API 使用固定端点。
struct TranslationOptions {
    var pdf: String
    var runDirectory: String
    var provider: String
    var model: String
    var effort: String
    var baseURL: String
    var outputPDF: String
    var runQA: Bool
    var layoutMode = "paragraph"
    var domain = "atmospheric-science"
    var referencePolicy = "preserve"
    var agyBin = ""
    var geminiKeyFile = ""

    static func usesLocalLogin(_ provider: String) -> Bool {
        provider == "codex-local" || provider == "antigravity-local"
    }

    static func usesCustomEndpoint(_ provider: String) -> Bool {
        !usesLocalLogin(provider) && provider != "openai-api" && provider != "gemini-api"
    }

    // 每个翻译进程只接收当前服务的密钥。检查和导出无需 API 凭据。
    static func keyEnvironment(_ inherited: [String: String], provider: String,
                               key: String, includeKey: Bool, geminiKeyFile: String = "") -> [String: String] {
        var environment = inherited
        environment.removeValue(forKey: "OPENAI_API_KEY")
        environment.removeValue(forKey: "PAPERLOCALE_API_KEY")
        environment.removeValue(forKey: "GEMINI_API_KEY")
        if includeKey && !usesLocalLogin(provider) {
            if provider == "gemini-api" {
                // 选了文件时，CLI 直接读取该文件。窗口里的其他服务密钥不会沿用。
                if geminiKeyFile.isEmpty { environment["GEMINI_API_KEY"] = inherited["GEMINI_API_KEY"] }
            } else {
                let name = provider == "openai-api" ? "OPENAI_API_KEY" : "PAPERLOCALE_API_KEY"
                environment[name] = key.isEmpty ? inherited[name] : key
            }
        }
        return environment
    }

    static func cliEnvironment(provider: String, key: String, includeKey: Bool,
                               geminiKeyFile: String = "") -> [String: String] {
        var environment = keyEnvironment(ProcessInfo.processInfo.environment, provider: provider,
            key: key, includeKey: includeKey, geminiKeyFile: geminiKeyFile)
        // 从 Finder 启动时也能定位用户安装的 CLI 和兼容脚本。
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        environment["PATH"] = "\(home)/.local/bin:/opt/homebrew/bin:/usr/local/bin:" + (environment["PATH"] ?? "/usr/bin:/bin")
        environment["PYTHONUNBUFFERED"] = "1"
        return environment
    }

    var arguments: [String] {
        var args = ["run", pdf, "--run-dir", runDirectory, "--provider", provider,
                    "--model", model, "--layout-mode", layoutMode,
                    "--target-language", "zh-CN", "--domain", domain,
                    "--unattended", "--no-wait-on-error"]
        if referencePolicy != "preserve" { args += ["--reference-policy", referencePolicy] }
        if provider == "codex-local" {
            args += ["--reasoning-effort", effort]
        } else if provider == "antigravity-local" {
            if !effort.isEmpty { args += ["--reasoning-effort", effort] }
            if !agyBin.isEmpty { args += ["--agy-bin", agyBin] }
        } else if provider == "openai-api" {
            args += ["--api-key-env", "OPENAI_API_KEY"]
        } else if provider == "gemini-api" {
            if !effort.isEmpty { args += ["--reasoning-effort", effort] }
            if !geminiKeyFile.isEmpty { args += ["--api-key-file", geminiKeyFile] }
        } else {
            args += ["--base-url", baseURL, "--api-key-env", "PAPERLOCALE_API_KEY"]
        }
        if !outputPDF.isEmpty { args += ["--output-pdf", outputPDF] }
        if !runQA && layoutMode != "legacy" { args += ["--no-qa"] }
        return args
    }
}

struct GeminiModelCatalog: Decodable {
    struct Model: Decodable, Identifiable {
        let id: String
        let label: String
        let reasoningEfforts: [String]
        let defaultReasoningEffort: String?

        enum CodingKeys: String, CodingKey {
            case id, label
            case reasoningEfforts = "reasoning_efforts"
            case defaultReasoningEffort = "default_reasoning_effort"
        }
    }

    let provider: String
    let models: [Model]
    let defaultModel: String

    enum CodingKeys: String, CodingKey {
        case provider, models
        case defaultModel = "default_model"
    }

    enum CatalogError: LocalizedError {
        case command, response

        var errorDescription: String? {
            switch self {
            case .command: return "无法读取 Gemini 模型目录。请在翻译设置中选择支持 Gemini API 的 PaperLocale CLI。"
            case .response: return "PaperLocale CLI 返回的 Gemini 模型目录无效。请核对 App 和 CLI 版本。"
            }
        }
    }

    static func decode(_ data: Data) throws -> Self {
        let catalog = try? JSONDecoder().decode(Self.self, from: data)
        guard let catalog, catalog.provider == "gemini-api",
              catalog.models.contains(where: { $0.id == catalog.defaultModel }),
              Set(catalog.models.map(\.id)).count == catalog.models.count,
              catalog.models.allSatisfy({ model in
                  validIdentifier(model.id) && !model.label.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
                  Set(model.reasoningEfforts).count == model.reasoningEfforts.count &&
                  model.reasoningEfforts.allSatisfy(validIdentifier) &&
                  (model.defaultReasoningEffort.map(model.reasoningEfforts.contains) ?? true)
              }) else { throw CatalogError.response }
        return catalog
    }

    private static func validIdentifier(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.allSatisfy {
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || [45, 46, 95].contains($0)
        }
    }

    static func load(cli: String) async throws -> Self {
        // 目录来自 CLI 的本地能力表。查询不接触密钥文件，也不向子进程传 API 密钥。
        let environment = TranslationOptions.cliEnvironment(provider: "gemini-api", key: "", includeKey: false)
        return try await Task.detached(priority: .userInitiated) {
            let task = Process()
            let pipe = Pipe()
            task.executableURL = URL(fileURLWithPath: cli)
            task.arguments = ["provider-models", "--provider", "gemini-api", "--json"]
            task.environment = environment
            task.standardInput = FileHandle.nullDevice
            task.standardOutput = pipe
            task.standardError = FileHandle.nullDevice
            do {
                try task.run()
            } catch {
                throw CatalogError.command
            }
            let timeout = DispatchWorkItem { if task.isRunning { task.terminate() } }
            // 初次启动 CLI 还需载入本机 PDF 依赖。高负载时也给冷启动留出时间。
            DispatchQueue.global().asyncAfter(deadline: .now() + 30, execute: timeout)
            defer { timeout.cancel() }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            guard task.terminationStatus == 0 else { throw CatalogError.command }
            return try decode(data)
        }.value
    }
}

enum OpenAIProjectModels {
    private static let endpoint = URL(string: "https://api.openai.com/v1/models")!

    enum RequestError: LocalizedError {
        case keyFormat, response, http(Int)

        var errorDescription: String? {
            switch self {
            case .keyFormat: return "请输入有效的 OpenAI API 密钥。密钥中不能有空格或换行。"
            case .response: return "OpenAI 返回的模型列表无法读取。请重试。"
            case .http(401): return "OpenAI 拒绝了 API 密钥（HTTP 401）。请检查密钥后重试。"
            case .http(403): return "API 密钥没有读取模型列表的权限（HTTP 403）。"
            case .http(let status): return "OpenAI 未能返回模型列表（HTTP \(status)）。请重试。"
            }
        }
    }

    static func isValidAPIKey(_ apiKey: String) -> Bool {
        !apiKey.isEmpty && apiKey.utf8.allSatisfy { (33...126).contains($0) }
    }

    static func request(apiKey: String) throws -> URLRequest {
        // 与翻译 Provider 使用相同的密钥格式。仅访问官方地址，并禁止跟随重定向。
        guard isValidAPIKey(apiKey) else {
            throw RequestError.keyFormat
        }
        var request = URLRequest(url: endpoint, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
        request.httpMethod = "GET"
        request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        return request
    }

    static func load(apiKey: String) async throws -> [String] {
        let request = try request(apiKey: apiKey)
        let session = URLSession(configuration: .ephemeral, delegate: NoRedirect(), delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw RequestError.response }
        return try modelIDs(data, status: http.statusCode)
    }

    static func modelIDs(_ data: Data, status: Int) throws -> [String] {
        guard (200..<300).contains(status) else { throw RequestError.http(status) }
        struct List: Decodable {
            struct Model: Decodable { let id: String }
            let data: [Model]
        }
        guard let list = try? JSONDecoder().decode(List.self, from: data) else { throw RequestError.response }
        // 列表只返回模型身份，无法据此确认 Responses 结构化输出能力。
        // 排除明确面向非正文任务的系列；其余 ID 按 API 返回原样显示。
        let nonText = ["text-embedding-", "gpt-image-", "chatgpt-image-", "dall-e-", "whisper-", "tts-",
                       "omni-moderation-", "text-moderation-", "sora-"]
        let otherModes: Set<Substring> = ["audio", "realtime", "transcribe", "tts"]
        let ids = list.data.map(\.id).filter { id in
            guard !id.isEmpty, !id.contains(where: \.isWhitespace) else { return false }
            let fields = id.lowercased().split(separator: ":", maxSplits: 2)
            let family = fields.first == "ft" && fields.count > 1 ? fields[1] : Substring(id.lowercased())
            return !nonText.contains(where: family.hasPrefix)
                && otherModes.isDisjoint(with: family.split(separator: "-"))
        }
        return Set(ids).sorted()
    }

    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                        completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }
}

// Codex 的本机模型目录提供当前账户可见名称与能力；仅取 CLI 支持的档位，
// 不读取登录材料。没有目录时仅提供 CLI 已有默认模型，其他模型可走兼容 API。
struct CodexModelChoice {
    let name: String
    let efforts: [String]

    static func load() -> [CodexModelChoice] {
        let path = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".codex/models_cache.json")
        let allowed = Set(["none", "low", "medium", "high", "xhigh", "max"])
        if let data = try? Data(contentsOf: path),
           let document = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let models = document["models"] as? [[String: Any]] {
            let choices = models.compactMap { item -> CodexModelChoice? in
                guard let name = item["slug"] as? String, name.hasPrefix("gpt-"),
                      let levels = item["supported_reasoning_levels"] as? [[String: Any]] else { return nil }
                let efforts = levels.compactMap { $0["effort"] as? String }.filter { allowed.contains($0) }
                return efforts.isEmpty ? nil : CodexModelChoice(name: name, efforts: efforts)
            }
            if !choices.isEmpty { return choices }
        }
        return [CodexModelChoice(name: "gpt-6-sol", efforts: ["low", "medium", "high", "xhigh", "max"])]
    }
}

// 后端提供可选动作及诊断，前端不按错误字符串猜修复办法。
struct RepairAction: Decodable, Identifiable {
    let key: String
    let label: String
    var id: String { key }
}
struct SourceIssue: Decodable {
    // 旧断点只有原文/页码。新诊断字段可选，确保更新后仍能打开旧错误报告。
    let id: String?
    let target: String?
    let errors: [String]?
    let validation_source: String?
    let rule_details: [RuleDetail]?
    let anchors: [String: String]?
    let regions: [SourceRegion]?
    let source: String
    let pages: [Int]?
    var pageLabel: String {
        let located = pages ?? regions.map { Array(Set($0.map(\.page))).sorted() } ?? []
        return located.isEmpty ? "页码未定位" : "PDF 第 " + located.map(String.init).joined(separator: ", ") + " 页"
    }
}
struct SourceRegion: Decodable, Equatable {
    let page: Int
    let rect: [Double]
}
struct SourcePageContext: Decodable {
    let page: Int
    let source: String
}
struct RuleDetail: Decodable {
    let code: String
    let title: String
    let message: String
    let guidance: String
}
struct ErrorClassification: Decodable {
    let code: String
    let title: String
    let guidance: String
}
struct RepairReport: Decodable, Identifiable {
    let source_pdf: String?
    let source_sha256: String?
    let classification: ErrorClassification?
    let error_id: String
    let message: String
    let solution: String
    let items: [SourceIssue]
    let page_context: [SourcePageContext]?
    let actions: [RepairAction]
    var id: String { error_id }
}
struct JobProgress: Decodable {
    let stage: String
    let fraction: Double
    let completed: Int
    let total: Int

    var displayStage: String {
        switch stage {
        case "机器 QA": return "正在运行机器检查"
        case "完成", "完成（待人工验收）": return "翻译完成 · 机器检查通过"
        case "完成（未运行 QA）": return "候选译文已生成 · 未运行机器检查"
        default: return stage
        }
    }

    // 页码留在实时状态栏，进程面板只为整项操作记录一次。
    var phase: String { displayStage.components(separatedBy: " · 第 ")[0] }
}

// 与 Python workspaces.run_directory 使用完全相同的 UTF-8 路径摘要，避免同名 PDF 共用缓存。
enum WorkspacePaths {
    static var defaultRoot: String {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("paperlocale").path
    }
    static func runDirectory(pdf: String, root: String) -> URL {
        let source = URL(fileURLWithPath: (pdf as NSString).expandingTildeInPath)
            .standardizedFileURL.resolvingSymlinksInPath()
        let digest = SHA256.hash(data: Data(source.path.utf8)).map { String(format: "%02x", $0) }.joined()
        return URL(fileURLWithPath: (root as NSString).expandingTildeInPath)
            .appendingPathComponent(source.deletingPathExtension().lastPathComponent + "-" + digest.prefix(12))
    }
}
