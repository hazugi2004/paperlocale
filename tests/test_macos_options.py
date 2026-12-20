"""验证 Swift 启动参数及官方模型列表请求和解析合同。"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("xcrun"), "需要 macOS Swift 编译器")
class MacOSOptionsTest(unittest.TestCase):
    def test_provider_and_output_arguments(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "main.swift"
            main.write_text('''
import Foundation
for provider in ["codex-local", "antigravity-local", "openai-api", "gemini-api", "openai-compatible", "qwen-mt"] {
    for qa in [true, false] {
        let options = TranslationOptions(pdf: "/源 文.pdf", runDirectory: "/断点",
            provider: provider, model: "test-model", effort: "medium",
            baseURL: "https://example.com/v1", outputPDF: "/译文 目录/结果.pdf", runQA: qa)
        let args = options.arguments
        let localLogin = TranslationOptions.usesLocalLogin(provider)
        precondition(args.contains("--reasoning-effort") == (localLogin || provider == "gemini-api"))
        precondition(!args.contains("--api-key-file"))
        precondition(args.contains("--base-url") == (provider == "openai-compatible" || provider == "qwen-mt"))
        if let key = args.firstIndex(of: "--api-key-env") {
            precondition(!localLogin)
            precondition(args[key + 1] == (provider == "openai-api" ? "OPENAI_API_KEY" : "PAPERLOCALE_API_KEY"))
        } else { precondition(localLogin || provider == "gemini-api") }
        precondition(args.contains("--no-qa") == !qa)
        precondition(args[args.firstIndex(of: "--model")! + 1] == "test-model")
        precondition(args[args.firstIndex(of: "--output-pdf")! + 1] == "/译文 目录/结果.pdf")
        precondition(args[1] == "/源 文.pdf")
    }
}

let agy = TranslationOptions(pdf: "/源.pdf", runDirectory: "/断点", provider: "antigravity-local",
    model: "gemini-4-hydrogen-medium", effort: "", baseURL: "", outputPDF: "", runQA: true,
    agyBin: "/path with spaces/agy").arguments
precondition(!agy.contains("--reasoning-effort"))
precondition(agy[agy.firstIndex(of: "--agy-bin")! + 1] == "/path with spaces/agy")
let gemini = TranslationOptions(pdf: "/源.pdf", runDirectory: "/断点", provider: "gemini-api",
    model: "gemini-test", effort: "", baseURL: "", outputPDF: "", runQA: true,
    geminiKeyFile: "/fixture path/Gemini.key").arguments
precondition(!gemini.contains("--reasoning-effort") && !gemini.contains("--api-key-env") && !gemini.contains("--base-url"))
precondition(gemini[gemini.firstIndex(of: "--api-key-file")! + 1] == "/fixture path/Gemini.key")
precondition(!TranslationOptions.usesCustomEndpoint("gemini-api"))
let inherited = ["OPENAI_API_KEY": "official-test-key", "PAPERLOCALE_API_KEY": "compatible-test-key",
                 "GEMINI_API_KEY": "gemini-test-key", "PATH": "/test"]
precondition(TranslationOptions.keyEnvironment(inherited, provider: "openai-api", key: "window-test-key", includeKey: true)
    == ["OPENAI_API_KEY": "window-test-key", "PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "openai-api", key: "", includeKey: true)
    == ["OPENAI_API_KEY": "official-test-key", "PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "qwen-mt", key: "", includeKey: true)
    == ["PAPERLOCALE_API_KEY": "compatible-test-key", "PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "codex-local", key: "", includeKey: true)
    == ["PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "antigravity-local", key: "window-test-key", includeKey: true)
    == ["PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "openai-api", key: "window-test-key", includeKey: false)
    == ["PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "gemini-api", key: "window-test-key", includeKey: true)
    == ["GEMINI_API_KEY": "gemini-test-key", "PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "gemini-api", key: "", includeKey: true,
    geminiKeyFile: "/fixture path/Gemini.key") == ["PATH": "/test"])
precondition(TranslationOptions.keyEnvironment(inherited, provider: "gemini-api", key: "", includeKey: false)
    == ["PATH": "/test"])
let catalogJSON = #"{"provider":"gemini-api","default_model":"fixture","models":[{"id":"fixture","label":"Test name","reasoning_efforts":["medium","xhigh"],"default_reasoning_effort":"medium"},{"id":"no-levels","label":"No levels","reasoning_efforts":[],"default_reasoning_effort":null}]}"#
let geminiCatalog = try GeminiModelCatalog.decode(Data(catalogJSON.utf8))
precondition(geminiCatalog.defaultModel == "fixture")
precondition(geminiCatalog.models.first?.reasoningEfforts == ["medium", "xhigh"])
precondition(geminiCatalog.models.last?.reasoningEfforts.isEmpty == true)
for malformed in [
    catalogJSON.replacingOccurrences(of: "gemini-api", with: "openai-api"),
    catalogJSON.replacingOccurrences(of: #""default_model":"fixture""#, with: #""default_model":"missing""#),
    catalogJSON.replacingOccurrences(of: #""default_reasoning_effort":"medium""#, with: #""default_reasoning_effort":"low""#)
] {
    do {
        _ = try GeminiModelCatalog.decode(Data(malformed.utf8))
        preconditionFailure("invalid catalog was accepted")
    } catch GeminiModelCatalog.CatalogError.response {}
}
let request = try OpenAIProjectModels.request(apiKey: "window-test-key")
precondition(request.url?.absoluteString == "https://api.openai.com/v1/models")
precondition(request.httpMethod == "GET" && request.httpBody == nil)
precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer window-test-key")
do {
    _ = try OpenAIProjectModels.request(apiKey: "window test key")
    preconditionFailure("key containing a space was accepted")
} catch OpenAIProjectModels.RequestError.keyFormat {}
let catalog = Data("""
{"object":"list","data":[
    {"id":"gpt-5.4-2026-03-05","owned_by":"openai"},{"id":"gpt-5.4"},{"id":"gpt-5.4"},
    {"id":"ft:gpt-4.1:org:audio-review:suffix"},{"id":"custom-Text"},
    {"id":"text-embedding-3-small"},{"id":"gpt-4o-realtime-preview"},{"id":"gpt-4o-audio-preview"},
    {"id":"gpt-4o-mini-transcribe"},{"id":"gpt-image-1"},{"id":"omni-moderation-latest"},{"id":"tts-1"}
]}
""".utf8)
let models = try OpenAIProjectModels.modelIDs(catalog, status: 200)
precondition(models == ["custom-Text", "ft:gpt-4.1:org:audio-review:suffix", "gpt-5.4", "gpt-5.4-2026-03-05"])
let empty = try OpenAIProjectModels.modelIDs(Data(#"{"data":[]}"#.utf8), status: 200)
precondition(empty.isEmpty)
do {
    _ = try OpenAIProjectModels.modelIDs(catalog, status: 401)
    preconditionFailure("authentication error was parsed as a model catalog")
} catch OpenAIProjectModels.RequestError.http(401) {}
do {
    _ = try OpenAIProjectModels.modelIDs(Data("{}".utf8), status: 200)
    preconditionFailure("invalid response was parsed as a model catalog")
} catch OpenAIProjectModels.RequestError.response {}
let legacy = TranslationOptions(pdf: "/源 文.pdf", runDirectory: "/旧断点", provider: "codex-local",
    model: "original-model", effort: "high", baseURL: "", outputPDF: "", runQA: false,
    layoutMode: "legacy", domain: "general", referencePolicy: "translate-titles").arguments
precondition(!legacy.contains("--no-qa"))
precondition(legacy[legacy.firstIndex(of: "--layout-mode")! + 1] == "legacy")
precondition(legacy[legacy.firstIndex(of: "--domain")! + 1] == "general")
precondition(legacy[legacy.firstIndex(of: "--reference-policy")! + 1] == "translate-titles")
print("Swift provider and output options passed")
''')
            binary = Path(directory) / "options-test"
            subprocess.run(["xcrun", "swiftc", str(root / "macos/TranslationOptions.swift"),
                            str(main), "-o", str(binary)], check=True, capture_output=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
            self.assertIn("passed", result.stdout)
