import SwiftUI
import UniformTypeIdentifiers

@main
struct PracticeApp: App {
    var body: some Scene { WindowGroup { LibraryView() } }
}

struct LibraryView: View {
    @State private var decks: [DeckEntry] = []
    @State private var path: [DeckEntry] = []
    @State private var counts: [UUID: PracticeCounts] = [:]
    @State private var importing = false
    @State private var error: String?
    @Environment(\.scenePhase) private var scenePhase

    private func refresh() throws {
        let files = try FileManager.default.contentsOfDirectory(at: .documentsDirectory, includingPropertiesForKeys: nil)
        decks = files.filter { $0.pathExtension.lowercased() == "ankipractice" }
            .compactMap { try? Deck($0).entry() }.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
        for entry in decks {
            counts[entry.exportID] = try Checkpoint(for: entry).load(count: entry.count).counts(total: entry.count)
        }
    }

    private func open(_ source: URL) {
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        do {
            let original = source.standardizedFileURL
            let entry = try Deck(original).entry()
            if let existing = decks.first(where: { $0.exportID == entry.exportID }) {
                path = [existing]
            } else if original.deletingLastPathComponent() == URL.documentsDirectory.standardizedFileURL {
                try refresh()
                path = [entry]
            } else {
                let target = URL.documentsDirectory.appending(component: entry.exportID.uuidString + ".ankipractice")
                try FileManager.default.copyItem(at: original, to: target)
                try refresh()
                path = [try Deck(target).entry()]
            }
        } catch { self.error = error.localizedDescription }
    }

    var body: some View {
        NavigationStack(path: $path) {
            List(decks) { deck in
                NavigationLink(value: deck) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(deck.title).font(.headline)
                        if let totals = counts[deck.exportID] {
                            CounterRow(counts: totals)
                        }
                    }
                }
            }
            .overlay {
                if decks.isEmpty {
                    ContentUnavailableView {
                        Label("No practice decks", systemImage: "rectangle.stack")
                    } description: {
                        Text("In donkie on your Mac, open a deck and choose Export for iPhone.")
                    } actions: {
                        Button("Open deck…") { importing = true }.buttonStyle(.borderedProminent)
                    }
                }
            }
            .navigationTitle("Practice decks")
            .toolbar {
                Button { importing = true } label: { Label("Open deck", systemImage: "plus") }
            }
            .navigationDestination(for: DeckEntry.self) { entry in SessionView(entry: entry) }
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
        .onOpenURL(perform: open)
        .fileImporter(isPresented: $importing, allowedContentTypes: [UTType(exportedAs: "com.ahmedelamin.ankipractice.deck")]) { result in
            switch result {
            case .success(let url): open(url)
            case .failure(let err): error = err.localizedDescription
            }
        }
        .alert("Couldn’t open deck", isPresented: Binding(get: { error != nil }, set: { if !$0 { error = nil } })) {
            Button("OK") { error = nil }
        } message: { Text(error ?? "") }
    }
}

struct CounterRow: View {
    let counts: PracticeCounts

    var body: some View {
        HStack(spacing: 12) {
            Text("New \(counts.new)").foregroundStyle(.blue)
            Text("Learning \(counts.learning)").foregroundStyle(.red)
            Text("Done \(counts.done)").foregroundStyle(.green)
        }
        .font(.subheadline)
        .monospacedDigit()
        .accessibilityElement(children: .combine)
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
        if !next.finished, let deck {
            (ordinal, html) = try deck.card(at: next.cards[next.index], answer: answer)
            next.currentShown = true
        }
        if !answer { try checkpoint?.save(next) }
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
        guard var next = pass, showingAnswer else { return }
        do {
            next.grade(right: right)
            try display(next, answer: false)
        } catch { self.error = error.localizedDescription }
    }

    var body: some View {
        VStack(spacing: 12) {
            if let pass, let deck {
                CounterRow(counts: pass.counts(total: entry.count))
                if pass.finished {
                    Spacer()
                    ContentUnavailableView(entry.count == 0 ? "This deck is empty" : "Deck complete",
                                           systemImage: "checkmark.circle")
                    if entry.count > 0 {
                        Button("Practice again") { start(again: true) }.buttonStyle(.borderedProminent)
                    }
                    Spacer()
                } else {
                    HStack {
                        Text("Pass \(pass.number)").bold()
                        Spacer()
                        Text("Card \(pass.index + 1) of \(pass.cards.count)").monospacedDigit()
                    }.font(.subheadline).foregroundStyle(.secondary).padding(.horizontal)
                    ProgressView(value: Double(pass.index), total: Double(pass.cards.count)).padding(.horizontal)
                    CardView(deck: deck, html: html, ordinal: ordinal)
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
                        Button {
                            do { try display(pass, answer: true) } catch { self.error = error.localizedDescription }
                        } label: { Text("Show answer").frame(maxWidth: .infinity) }.padding(.horizontal)
                    }
                }
            } else { ProgressView() }
        }
        .padding(.vertical, 8)
        .controlSize(.large)
        .buttonStyle(.borderedProminent)
        .navigationTitle(entry.title)
        .navigationBarTitleDisplayMode(.inline)
        .onAppear { if deck == nil { start() } }
        .alert("Couldn’t continue practice", isPresented: Binding(get: { error != nil }, set: { if !$0 { error = nil } })) {
            Button("Back to decks") { dismiss() }
        } message: { Text(error ?? "") }
    }
}
