import SwiftUI
import UniformTypeIdentifiers

@main
struct PracticeApp: App {
    var body: some Scene { WindowGroup { LibraryView() } }
}

struct LibraryView: View {
    @StateObject private var sync = SyncStore()
    @State private var confirmingSignOut = false
    @State private var decks: [DeckEntry] = []
    @State private var path: [DeckEntry] = []
    @State private var counts: [UUID: PracticeCounts] = [:]
    @State private var search = ""
    @State private var importing = false
    @State private var error: String?
    @Environment(\.scenePhase) private var scenePhase

    private func refresh() throws {
        let files = try FileManager.default.contentsOfDirectory(at: .documentsDirectory, includingPropertiesForKeys: nil)
        decks = files.filter { $0.pathExtension.lowercased() == "ankipractice" }
            .compactMap { try? Deck($0).entry() }.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
        if let store = sync.database {
            decks = try decks.filter { try !store.adopt($0) }
            try sync.refresh()
        }
        for entry in decks {
            counts[entry.exportID] = try Checkpoint(for: entry).load(count: entry.count).counts(total: entry.count)
        }
    }

    private func signIn() {
        Task { do { try await GoogleLogin.start() } catch { self.error = error.localizedDescription } }
    }

    private func open(_ source: URL) {
        if source.scheme == "com.ahmedelamin.donkie" {
            Task { do { try await sync.completeSignIn(source); path = [] } catch { self.error = error.localizedDescription } }
            return
        }
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        do {
            let original = source.standardizedFileURL
            let entry = try Deck(original).entry()
            let target = URL.documentsDirectory.appending(component: entry.exportID.uuidString + ".ankipractice")
            let saved: DeckEntry
            if original.deletingLastPathComponent() == URL.documentsDirectory.standardizedFileURL {
                saved = entry
            } else {
                if !FileManager.default.fileExists(atPath: target.path) {
                    try FileManager.default.copyItem(at: original, to: target)
                }
                saved = try Deck(target).entry()
            }
            try refresh()
            if let imported = decks.first(where: { $0.exportID == saved.exportID }) {
                path = [imported]
            } else if let synced = sync.entries.first(where: { $0.title == saved.title }) {
                path = [synced]
            }
        } catch { self.error = error.localizedDescription }
    }

    var body: some View {
        NavigationStack(path: $path) {
            DeckOutlineList(entries: sync.entries + decks, search: search, counts: { deck in
                deck.scope.flatMap { sync.counts[$0] } ?? counts[deck.exportID]
            }, study: { deck in
                TimingProbe.tapped()
                path.append(deck)
            })
            .overlay {
                if decks.isEmpty && sync.entries.isEmpty {
                    ContentUnavailableView {
                        Label("No practice decks", systemImage: "rectangle.stack")
                    } description: {
                        Text(sync.credentials == nil ? "Sign in to download your decks and sync your practice." : sync.status)
                    } actions: {
                        if sync.credentials == nil { Button("Sign in with Google", action: signIn).buttonStyle(.borderedProminent) }
                        Button("Open deck…") { importing = true }.buttonStyle(.borderedProminent)
                    }
                }
            }
            .navigationTitle("Practice decks")
            .searchable(text:$search,prompt:"Find a deck")
            .toolbar {
                Menu {
                    if let email = sync.credentials?.email {
                        Text(email)
                        Button("Download all decks for offline study") {sync.cacheForOffline()}
                        Button("Sign in with Google", action: signIn)
                        Button("Sign out", role: .destructive) { confirmingSignOut = true }
                    } else {
                        Button("Sign in with Google", action: signIn)
                    }
                } label: { Label("Account", systemImage: "person.crop.circle") }
                if sync.credentials != nil {
                    Button { Task { await sync.sync() } } label: { Label("Sync now",systemImage:"arrow.triangle.2.circlepath") }.disabled(sync.busy)
                }
                Button { importing = true } label: { Label("Open deck", systemImage: "plus") }
            }
            .navigationDestination(for: DeckEntry.self) { entry in
                if entry.scope != nil { SyncedSessionView(entry:entry,sync:sync) }
                else { SessionView(entry: entry) }
            }
            .safeAreaInset(edge:.bottom) {
                if sync.credentials != nil && !sync.status.isEmpty { Text(sync.status).font(.footnote).foregroundStyle(.secondary) }
            }
        }
        .onChange(of: scenePhase, initial: true) { _, phase in
            if phase == .active {
                do { try refresh() } catch { self.error = error.localizedDescription }
            }
        }
        .onChange(of: path) { _, newPath in
            if newPath.isEmpty {
                do { try refresh() } catch { self.error = error.localizedDescription }
            }
        }
        .onChange(of:sync.catalogChange) { _,_ in
            do { try refresh() } catch { self.error=error.localizedDescription }
        }
        .task(id:scenePhase) {
            guard scenePhase == .active else { return }
            repeat {
                await sync.sync()
                try? await Task.sleep(for:.seconds(15))
            } while !Task.isCancelled
        }
        .confirmationDialog("Sign out of donkie on this iPhone?", isPresented: $confirmingSignOut) {
            Button("Sign out", role: .destructive) {
                Task { do { try await sync.signOut(); path = [] } catch { self.error = error.localizedDescription } }
            }
        }
        .onOpenURL(perform: open)
        .fileImporter(isPresented: $importing, allowedContentTypes: [UTType(exportedAs: "com.ahmedelamin.ankipractice.deck")]) { result in
            switch result {
            case .success(let url): open(url)
            case .failure(let err): error = err.localizedDescription
            }
        }
        .alert("donkie", isPresented: Binding(get: { error != nil }, set: { if !$0 { error = nil } })) {
            Button("OK") { error = nil }
        } message: { Text(error ?? "") }
    }
}

struct CounterRow: View {
    let counts: PracticeCounts
    var font: Font = .subheadline

    var body: some View {
        HStack(spacing: 12) {
            Text("New \(counts.new)").foregroundStyle(.blue)
            Text("Learning \(counts.learning)").foregroundStyle(.red)
            Text("Done \(counts.done)").foregroundStyle(.green)
        }
        .font(font)
        .monospacedDigit()
        .accessibilityElement(children: .combine)
    }
}

struct StudyLayout<Content: View>: View {
    let counts: PracticeCounts?
    let pass: Int?
    let onStudyTap: (Bool) -> Void
    @ViewBuilder var content: Content
    @ScaledMetric(relativeTo: .caption) private var footerHeight: CGFloat = 16

    var body: some View {
        GeometryReader { area in
            // The controls already clear the safe edge by 8 points. Use the idle space
            // beneath them, leaving clearance for the home indicator on short insets.
            let extensionBelow = min(footerHeight + 2 - 8, max(0, area.safeAreaInsets.bottom - 16))
            VStack(spacing: 0) {
                VStack(spacing: 12) { content }
                if let counts, let pass {
                    HStack(spacing: 12) {
                        CounterRow(counts: counts, font: .caption)
                        Text("Pass \(pass)").font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    }
                    .lineLimit(1).minimumScaleFactor(0.75)
                    .frame(minHeight: footerHeight)
                    .padding(.top, 2)
                    .allowsHitTesting(false)
                }
            }
            .padding(.top, 8)
            .padding(.bottom, pass == nil ? 8 : -extensionBelow)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background {
                if pass != nil {
                    Color.clear.contentShape(Rectangle())
                        .onTapGesture { point in onStudyTap(point.x >= area.size.width / 2) }
                        .accessibilityHidden(true)
                }
            }
        }
    }
}

struct SessionView: View {
    let entry: DeckEntry
    @State private var deck: Deck?
    @State private var pass: Pass?
    @State private var checkpoint: Checkpoint?
    @State private var showingAnswer = false
    @State private var ordinal = 0
    @State private var html = ""
    @State private var error: String?
    @Environment(\.dismiss) private var dismiss

    private func display(_ state: Pass, answer: Bool) throws {
        var next = state
        let face = next.finished ? nil : try deck?.card(at: next.cards[next.index], answer: answer)
        if face != nil { next.currentShown = true }
        if !answer { try checkpoint?.save(next) }
        if let face { (ordinal, html) = face }
        showingAnswer = answer
        pass = next
    }

    private func start(again: Bool = false) {
        do {
            deck = try Deck(entry.url)
            let state = try Checkpoint(for: entry)
            checkpoint = state
            let next = again ? Pass(count: entry.count) : try state.load(count: entry.count)
            try display(next, answer: false)
        } catch { self.error = error.localizedDescription }
    }

    private func grade(right: Bool) {
        guard let previous = pass, showingAnswer else { return }
        var next = previous
        do {
            next.grade(right: right)
            try display(next, answer: false)
        } catch { self.error = error.localizedDescription }
    }

    private func reveal() {
        guard let pass, !pass.finished, !showingAnswer else { return }
        do { try display(pass, answer: true) } catch { self.error = error.localizedDescription }
    }

    private func studyTap(_ right: Bool) {
        if showingAnswer { grade(right: right) } else { reveal() }
    }

    private func undo() {
        guard var previous = pass, previous.history?.last != nil else { return }
        do {
            try previous.undo(count: entry.count)
            try display(previous, answer: false)
        } catch { self.error = error.localizedDescription }
    }

    var body: some View {
        StudyLayout(counts: pass?.counts(total: entry.count),
                    pass: pass.flatMap { $0.finished ? nil : $0.number }, onStudyTap: studyTap) {
            if let pass, let deck {
                if pass.finished {
                    CounterRow(counts: pass.counts(total: entry.count))
                    Spacer()
                    ContentUnavailableView(entry.count == 0 ? "This deck is empty" : "Deck complete",
                                           systemImage: "checkmark.circle")
                    if entry.count > 0 {
                        Button("Practice again") { start(again: true) }.buttonStyle(.borderedProminent)
                    }
                    Spacer()
                } else {
                    HStack {
                        Spacer()
                        Text("Card \(pass.index + 1) of \(pass.cards.count)").monospacedDigit()
                    }.font(.subheadline).foregroundStyle(.secondary).padding(.horizontal).allowsHitTesting(false)
                    ProgressView(value: Double(pass.index), total: Double(pass.cards.count)).padding(.horizontal).allowsHitTesting(false)
                    CardView(deck: deck, html: html, ordinal: ordinal,
                             faceID: "\(pass.number):\(pass.cards[pass.index]):\(showingAnswer)", onStudyTap: studyTap)
                    if showingAnswer {
                        HStack {
                            Button { grade(right: false) } label: {
                                Label("Wrong", systemImage: "xmark").frame(maxWidth: .infinity)
                            }.tint(.red)
                            Button { grade(right: true) } label: {
                                Label("Right", systemImage: "checkmark").frame(maxWidth: .infinity)
                            }.tint(.green)
                        }.padding(.horizontal)
                    } else {
                        Button(action: reveal) { Text("Show answer").frame(maxWidth: .infinity) }.padding(.horizontal)
                    }
                }
            } else { ProgressView() }
        }
        .controlSize(.large)
        .buttonStyle(.borderedProminent)
        .navigationTitle(entry.title)
        .navigationBarTitleDisplayMode(.inline)
        .reviewUndo(pass?.history?.last?.id, perform: undo)
        .onAppear { if deck == nil { start() } }
        .alert("Couldn’t continue practice", isPresented: Binding(get: { error != nil }, set: { if !$0 { error = nil } })) {
            Button("Back to decks") { dismiss() }
        } message: { Text(error ?? "") }
    }
}
