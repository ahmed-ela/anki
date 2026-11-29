import SwiftUI

/// The index already includes descendants in each real deck's counters. These nodes only
/// describe navigation and can also represent a missing parent of an imported deck.
private final class DeckBranch {
    let key: String
    let name: String
    var decks: [DeckEntry] = []
    var children: [DeckBranch] = []

    init(key: String, name: String) {
        self.key = key
        self.name = name
    }
}

private struct DeckOutline {
    struct Row: Identifiable {
        let title: String
        let deck: DeckEntry?
        let branch: String?
        let depth: Int
        var id: String { deck?.id ?? "folder:" + (branch ?? "") }
    }

    var roots: [DeckBranch] = []

    init(_ entries: [DeckEntry] = []) {
        var branches: [String: DeckBranch] = [:]
        for deck in entries {
            // A local export and a synced library may independently have the same path.
            var key = deck.scope == nil ? "imports:" : deck.exportID.uuidString + ":"
            var parent: DeckBranch?
            for component in deck.title.components(separatedBy: "::") {
                if parent != nil { key += "::" }
                key += component
                if let existing = branches[key] {
                    parent = existing
                } else {
                    let branch = DeckBranch(key: key, name: component)
                    if let parent { parent.children.append(branch) } else { roots.append(branch) }
                    branches[key] = branch
                    parent = branch
                }
            }
            parent?.decks.append(deck)
        }

        func ordered(_ first: DeckBranch, _ second: DeckBranch) -> Bool {
            let order = first.name.localizedStandardCompare(second.name)
            return order == .orderedSame ? first.key < second.key : order == .orderedAscending
        }
        roots.sort(by: ordered)
        for branch in branches.values where branch.children.count > 1 {
            branch.children.sort(by: ordered)
        }
    }

    func rows(expanded: Set<String>) -> [Row] {
        var result: [Row] = []
        func visit(_ branch: DeckBranch, at depth: Int) {
            let disclosure = branch.children.isEmpty ? nil : branch.key
            result.append(Row(title: branch.name, deck: branch.decks.first, branch: disclosure, depth: depth))
            for deck in branch.decks.dropFirst() {
                result.append(Row(title: branch.name, deck: deck, branch: nil, depth: depth))
            }
            if expanded.contains(branch.key) {
                for child in branch.children { visit(child, at: depth + 1) }
            }
        }
        for root in roots { visit(root, at: 0) }
        return result
    }
}

struct DeckOutlineList: View {
    let entries: [DeckEntry]
    let search: String
    let counts: (DeckEntry) -> PracticeCounts?
    let study: (DeckEntry) -> Void
    @AppStorage("expandedPracticeDecks") private var saved = Data()
    @State private var expanded: Set<String> = []
    @State private var outline = DeckOutline()

    private func toggle(_ key: String) {
        if !expanded.insert(key).inserted { expanded.remove(key) }
        if let data = try? JSONEncoder().encode(expanded) { saved = data }
    }

    private var rows: [DeckOutline.Row] {
        if search.isEmpty { return outline.rows(expanded: expanded) }
        // Search every full path, including subdecks hidden inside collapsed branches.
        return entries.filter { $0.title.localizedCaseInsensitiveContains(search) }
            .map { DeckOutline.Row(title: $0.title, deck: $0, branch: nil, depth: 0) }
    }

    var body: some View {
        List(rows) { row in
            HStack(spacing: 0) {
                if let key = row.branch {
                    let open = expanded.contains(key)
                    Button { toggle(key) } label: {
                        Image(systemName: open ? "chevron.down" : "chevron.forward")
                            .font(.subheadline.bold())
                            .frame(width: 44, height: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.borderless)
                    .accessibilityLabel(open ? "Collapse \(row.title)" : "Expand \(row.title)")
                } else if search.isEmpty {
                    Color.clear.frame(width: 44, height: 1).accessibilityHidden(true)
                }
                if let deck = row.deck {
                    Button { study(deck) } label: {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(row.title).font(.headline)
                            if let totals = counts(deck) { CounterRow(counts: totals) }
                        }
                        .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                } else if let key = row.branch {
                    Button { toggle(key) } label: {
                        Text(row.title).font(.headline)
                            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.leading, CGFloat(min(row.depth, 6)) * 10)
        }
        .onAppear { expanded = (try? JSONDecoder().decode(Set<String>.self, from: saved)) ?? [] }
        .onChange(of: entries, initial: true) { _, entries in outline = DeckOutline(entries) }
    }
}
