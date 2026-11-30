import SwiftUI
import UniformTypeIdentifiers
import WebKit

/// Only local resources in the exported deck are served. Card markup runs
/// inside this view, separately from the native grading and storage controls.
private final class MediaHandler: NSObject, WKURLSchemeHandler, WKNavigationDelegate {
    let deck: Deck
    private var requests: [ObjectIdentifier: Task<Void,Never>] = [:]
    init(deck: Deck) { self.deck = deck }

    func webView(_ webView: WKWebView, start task: WKURLSchemeTask) {
        let id=ObjectIdentifier(task)
        requests[id]=Task { @MainActor in
            defer {requests.removeValue(forKey:id)}
            do {
                guard let url=task.request.url,url.host=="deck" else {throw URLError(.badURL)}
                let name=String(url.path(percentEncoded:false).dropFirst())
                let data:Data
                if let cached=try? deck.media(named:name) {data=cached}
                else if let fetch=deck.fetchMedia {data=try await fetch(name)}
                else {throw URLError(.fileDoesNotExist)}
                guard !Task.isCancelled else {return}
                let mime=UTType(filenameExtension:url.pathExtension)?.preferredMIMEType ?? "application/octet-stream"
                task.didReceive(URLResponse(url:url,mimeType:mime,expectedContentLength:data.count,textEncodingName:nil))
                task.didReceive(data);task.didFinish()
            } catch {if !Task.isCancelled {task.didFailWithError(error)}}
        }
    }

    func webView(_ webView: WKWebView, stop task: WKURLSchemeTask) {
        requests.removeValue(forKey:ObjectIdentifier(task))?.cancel()
    }

    func webView(_ webView: WKWebView,didFinish navigation: WKNavigation!) {
        guard TimingProbe.enabled else {return}
        webView.callAsyncJavaScript("""
          if (window.MathJax?.startup) await MathJax.startup.promise;
          await Promise.all([...document.images].map(i=>i.decode()));
          await document.fonts.ready;
          await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
          return document.querySelector('#qa')?.innerText.length > 0 || document.images.length > 0;
          """, arguments:[:],in:nil,in:.page) {result in
            if case .success(let value)=result, value as? Bool==true {TimingProbe.painted()}
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(action.navigationType == .other && ["about", "ankipractice"].contains(action.request.url?.scheme ?? "") ? .allow : .cancel)
    }
}

// Tapping card content can move first responder into WebKit's view hierarchy.
final class PracticeWebView: WKWebView {
    var onReviewShake: (() -> Void)?
    override func motionEnded(_ motion: UIEvent.EventSubtype, with event: UIEvent?) {
        if motion == .motionShake, let onReviewShake { onReviewShake() }
        else { super.motionEnded(motion, with: event) }
    }
}

struct CardView: UIViewRepresentable {
    let deck: Deck
    let html: String
    let ordinal: Int
    let faceID: String
    let onStudyTap: (Bool) -> Void
    @Environment(\.colorScheme) private var scheme
    @Environment(\.onReviewShake) private var onReviewShake

    final class Coordinator: NSObject, WKScriptMessageHandler {
        var previous: String?
        var activeFace: String?
        var onStudyTap: ((Bool) -> Void)?

        func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
            guard message.frameInfo.isMainFrame, let body = message.body as? [String: Any],
                  let face = body["face"] as? String, face == activeFace,
                  let right = body["right"] as? Bool else { return }
            activeFace = nil
            onStudyTap?(right)
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> PracticeWebView {
        let config = WKWebViewConfiguration()
        if let url = Bundle.main.url(forResource: "study-tap", withExtension: "js"),
           let script = try? String(contentsOf: url, encoding: .utf8) {
            let world = WKContentWorld.defaultClient
            config.userContentController.add(context.coordinator, contentWorld: world, name: "studyTap")
            config.userContentController.addUserScript(WKUserScript(
                source: script + "\ninstallStudyTaps((face, right) => window.webkit.messageHandlers.studyTap.postMessage({face, right}));",
                injectionTime: .atDocumentEnd, forMainFrameOnly: true, in: world))
        }
        let handler = MediaHandler(deck: deck)
        config.setURLSchemeHandler(handler, forURLScheme: "ankipractice")
        config.websiteDataStore = .nonPersistent()
        config.allowsInlineMediaPlayback = true
        let view = PracticeWebView(frame: .zero, configuration: config)
        view.navigationDelegate = handler
        view.isOpaque = false
        view.backgroundColor = .clear
        return view
    }

    func updateUIView(_ view: PracticeWebView, context: Context) {
        view.onReviewShake = onReviewShake
        context.coordinator.onStudyTap = onStudyTap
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
        <body data-donkie-face="\(faceID)" class="card card\(ordinal + 1) mobile iphone \(dark ? "nightMode night_mode" : "")">\(reviewer)<main id="qa">\(html)</main>\(typeset)</body></html>
        """
        guard page != context.coordinator.previous else { return }
        context.coordinator.previous = page
        context.coordinator.activeFace = faceID
        view.loadHTMLString(page, baseURL: URL(string: "ankipractice://deck/"))
    }
}
