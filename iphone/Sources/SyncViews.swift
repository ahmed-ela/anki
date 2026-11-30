import SwiftUI

struct SyncedSessionView: View {
  let entry: DeckEntry
  @ObservedObject var sync: SyncStore
  @State private var catalogVersion = -1
  @State private var deck: Deck?
  @State private var card: SyncedCard?
  @State private var lastGrade: UUID?
  @State private var following: UUID?
  @State private var totals = PracticeCounts(new: 0, learning: 0, done: 0)
  @State private var showingAnswer = false
  @State private var html = ""
  @State private var ordinal = 0
  @State private var error = ""
  @State private var waiting = true
  @State private var requestID = UUID()
  @Environment(\.dismiss) private var dismiss

  private func load(reopen: Bool = false) throws {
    guard let store = sync.database, let scope = entry.scope else { return }
    if store.incremental, try !store.ready(scope) || (store.next(scope)?.position ?? 0) < 0 {
      startLoading()
      return
    }
    waiting = false
    let reload = reopen || deck == nil || catalogVersion != sync.catalogChange
    if reload {
      deck = try Deck(entry.url)
      deck?.fetchMedia = { [weak sync] name in
        guard let sync else { throw CancellationError() }
        return try await sync.asset(name, library: entry.exportID)
      }
      catalogVersion = sync.catalogChange
    }
    let next = try store.next(scope)
    if next != card || reload {
      showingAnswer = false
      if let next, let deck {
        (ordinal, html) = try deck.card(at: next.position, answer: false)
        try store.markSeen(next, following: following)
        sync.schedule()
      }
    }
    following = nil
    lastGrade = try store.lastAnswer(in: scope)?.id
    card = next
    totals = try store.counts(scope)
  }
  private func startLoading() {
    guard let scope = entry.scope else { return }
    let id = UUID()
    requestID = id
    waiting = true
    Task { @MainActor in
      do {
        try await sync.prepareDeck(scope)
        guard requestID == id else { return }
        try load(reopen: true)
        sync.cacheForOffline(scope)
      } catch { if requestID == id { self.error = error.localizedDescription } }
    }
  }
  private func act(_ fn: () throws -> Void) {
    do { try fn() } catch { self.error = error.localizedDescription }
  }
  private func grade(_ right: Bool) {
    guard showingAnswer, let card, let scope = entry.scope, let store = sync.database else { return }
    act {
      following = try store.recordAnswer(card, right: right, in: scope)
      lastGrade = following
      showingAnswer = false
      try load()
      sync.schedule()
    }
  }
  private func undo() {
    guard let grade = lastGrade, let scope = entry.scope, let store = sync.database, sync.credentials?.library == entry.exportID else { return }
    act {
      _ = try store.undo(grade, in: scope)
      following = nil
      requestID = UUID()
      showingAnswer = false
      try load(reopen: true)
      sync.schedule()
    }
  }
  private func reveal() {
    guard !waiting, !showingAnswer, let card, let deck else { return }
    act {
      (ordinal, html) = try deck.card(at: card.position, answer: true)
      showingAnswer = true
    }
  }
  private func studyTap(_ right: Bool) {
    guard !waiting else { return }
    if showingAnswer { grade(right) } else { reveal() }
  }
  var body: some View {
    StudyLayout(counts: totals, pass: waiting ? nil : card?.round, onStudyTap: studyTap) {
      if waiting {
        Spacer()
        ProgressView("Opening deck…")
        Spacer()
      } else if let card, let deck {
        CardView(deck: deck, html: html, ordinal: ordinal,
                 faceID: "\(card.id):\(card.round):\(showingAnswer)", onStudyTap: studyTap).id(ObjectIdentifier(deck))
        if showingAnswer {
          HStack {
            Button {
              grade(false)
            } label: {
              Label("Wrong", systemImage: "xmark").frame(maxWidth: .infinity)
            }.tint(.red)
            Button {
              grade(true)
            } label: {
              Label("Right", systemImage: "checkmark").frame(maxWidth: .infinity)
            }.tint(.green)
          }.padding(.horizontal)
        } else {
          Button(action: reveal) {
            Text("Show answer").frame(maxWidth: .infinity)
          }.padding(.horizontal)
        }
      } else {
        CounterRow(counts: totals)
        Spacer()
        ContentUnavailableView(
          entry.count == 0 ? "This deck is empty" : "Deck complete", systemImage: "checkmark.circle"
        )
        if totals.done > 0 {
          Button("Practice again") {
            act {
              if let scope = entry.scope {
                try sync.database?.restart(scope)
                lastGrade = nil
                following = nil
                try load()
                sync.schedule()
              }
            }
          }
        }
        Spacer()
      }
    }
    .controlSize(.large).buttonStyle(.borderedProminent)
    .navigationTitle(entry.title).navigationBarTitleDisplayMode(.inline)
    .reviewUndo(lastGrade, perform: undo)
    .onAppear { startLoading() }
    .onChange(of: sync.change) { _, _ in act { try load() } }
    .onDisappear {
      requestID = UUID()
      try? sync.refresh()
      sync.schedule()
    }
    .alert(
      "Couldn’t continue practice",
      isPresented: Binding(get: { !error.isEmpty }, set: { if !$0 { error = "" } })
    ) {
      Button("Back to decks") { dismiss() }
    } message: {
      Text(error)
    }
  }
}
