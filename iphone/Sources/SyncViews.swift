import SwiftUI

struct PairView: View {
  @ObservedObject var sync: SyncStore
  @Environment(\.dismiss) private var dismiss
  @State private var server = SyncStore.defaultServer
  @State private var code = ""
  @State private var error = ""
  @State private var working = false
  var body: some View {
    NavigationStack {
      Form {
        Section {
          TextField("Code from your Mac", text: $code).textInputAutocapitalization(.characters)
            .autocorrectionDisabled()
        } header: {
          Text("Pairing code")
        } footer: {
          Text("In donkie on your Mac, choose Tools → Pair iPhone with donkie.")
        }
        DisclosureGroup("Server") {
          TextField("HTTPS address", text: $server).keyboardType(.URL).textInputAutocapitalization(
            .never
          ).autocorrectionDisabled()
        }
        if !error.isEmpty { Text(error).foregroundStyle(.red) }
        Button(working ? "Pairing…" : "Pair") {
          working = true
          Task {
            do {
              try await sync.pair(server: server, code: code)
              dismiss()
            } catch { self.error = error.localizedDescription }
            working = false
          }
        }.disabled(working || code.isEmpty)
      }.navigationTitle("Pair with Mac")
        .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } } }
    }
  }
}

struct SyncedSessionView: View {
  let entry: DeckEntry
  @ObservedObject var sync: SyncStore
  @State private var catalogVersion = -1
  @State private var deck: Deck?
  @State private var card: SyncedCard?
  @State private var totals = PracticeCounts(new: 0, learning: 0, done: 0)
  @State private var showingAnswer = false
  @State private var html = ""
  @State private var ordinal = 0
  @State private var error = ""
  @Environment(\.dismiss) private var dismiss

  private func load(reopen: Bool = false) throws {
    guard let store = sync.database, let scope = entry.scope else { return }
    let reload = reopen || deck == nil || catalogVersion != sync.catalogChange
    if reload {
      deck = try Deck(entry.url)
      catalogVersion = sync.catalogChange
    }
    let next = try store.next(scope)
    if next != card || reload {
      showingAnswer = false
      if let next, let deck {
        (ordinal, html) = try deck.card(at: next.position, answer: false)
        try store.seen(next)
        sync.schedule()
      }
    }
    card = next
    totals = try store.counts(scope)
  }
  private func act(_ fn: () throws -> Void) {
    do { try fn() } catch { self.error = error.localizedDescription }
  }
  private func grade(_ right: Bool) {
    guard let card, let store = sync.database else { return }
    act {
      try store.grade(card, right: right)
      try load()
      sync.schedule()
    }
  }
  var body: some View {
    VStack(spacing: 12) {
      CounterRow(counts: totals)
      if let card, let deck {
        Text("Pass \(card.round)").font(.subheadline.bold()).foregroundStyle(.secondary)
        CardView(deck: deck, html: html, ordinal: ordinal).id(ObjectIdentifier(deck))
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
          Button {
            act {
              (ordinal, html) = try deck.card(at: card.position, answer: true)
              showingAnswer = true
            }
          } label: {
            Text("Show answer").frame(maxWidth: .infinity)
          }.padding(.horizontal)
        }
      } else {
        Spacer()
        ContentUnavailableView(
          entry.count == 0 ? "This deck is empty" : "Deck complete", systemImage: "checkmark.circle"
        )
        if totals.done > 0 {
          Button("Practice again") {
            act {
              if let scope = entry.scope {
                try sync.database?.restart(scope)
                try load()
                sync.schedule()
              }
            }
          }
        }
        Spacer()
      }
    }
    .padding(.vertical, 8).controlSize(.large).buttonStyle(.borderedProminent)
    .navigationTitle(entry.title).navigationBarTitleDisplayMode(.inline)
    .onAppear { act { try load(reopen: true) } }
    .onChange(of: sync.change) { _, _ in act { try load() } }
    .onDisappear {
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
