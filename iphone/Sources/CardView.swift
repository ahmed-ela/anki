import SwiftUI
import UniformTypeIdentifiers
import WebKit

/// Only local resources in the exported deck are served. Card markup runs
/// inside this view, separately from the native grading and storage controls.
private final class MediaHandler: NSObject, WKURLSchemeHandler, WKNavigationDelegate {
    let deck: Deck
    init(deck: Deck) { self.deck = deck }

    func webView(_ webView: WKWebView, start task: WKURLSchemeTask) {
        do {
            guard let url = task.request.url, url.host == "deck" else { throw URLError(.badURL) }
            let data = try deck.media(named: String(url.path(percentEncoded: false).dropFirst()))
            let mime = UTType(filenameExtension: url.pathExtension)?.preferredMIMEType ?? "application/octet-stream"
            task.didReceive(URLResponse(url: url, mimeType: mime, expectedContentLength: data.count, textEncodingName: nil))
            task.didReceive(data)
            task.didFinish()
        } catch { task.didFailWithError(error) }
    }

    func webView(_ webView: WKWebView, stop task: WKURLSchemeTask) {}

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(action.navigationType == .other && ["about", "ankipractice"].contains(action.request.url?.scheme ?? "") ? .allow : .cancel)
    }
}

struct CardView: UIViewRepresentable {
    let deck: Deck
    let html: String
    let ordinal: Int
    @Environment(\.colorScheme) private var scheme

    final class Coordinator {
        var previous: String?
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        let handler = MediaHandler(deck: deck)
        config.setURLSchemeHandler(handler, forURLScheme: "ankipractice")
        config.websiteDataStore = .nonPersistent()
        config.allowsInlineMediaPlayback = true
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = handler
        view.isOpaque = false
        view.backgroundColor = .clear
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        let dark = scheme == .dark
        let math = html.contains(#"\("#) || html.contains(#"\["#)
        let scripts = math ? """
        <script src="/_anki/js/mathjax.js"></script>
        <script src="/_anki/js/vendor/mathjax/tex-chtml-full.js"></script>
        """ : ""
        let typeset = math ? "<script>MathJax.startup.promise.then(() => MathJax.typesetPromise());</script>" : ""
        let occlusion = html.contains("anki.imageOcclusion") || html.contains("anki.setupImageCloze")
        let reviewer = occlusion ? #"<script src="/_anki/js/reviewer.js"></script>"# : ""
        let page = """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ankipractice: data:; media-src ankipractice: data:; font-src ankipractice: data:; style-src ankipractice: 'unsafe-inline'; script-src ankipractice: 'unsafe-inline'; connect-src 'none'; form-action 'none'; frame-src 'none'; base-uri 'none'">
        <style>body{font:-apple-system-body;padding:12px;margin:0;color:\(dark ? "white" : "black")}img,video,svg{max-width:100%;height:auto}pre{white-space:pre-wrap}</style>\(scripts)</head>
        <body class="card card\(ordinal + 1) mobile iphone \(dark ? "nightMode night_mode" : "")">\(reviewer)<main id="qa">\(html)</main>\(typeset)</body></html>
        """
        guard page != context.coordinator.previous else { return }
        context.coordinator.previous = page
        view.loadHTMLString(page, baseURL: URL(string: "ankipractice://deck/"))
    }
}
