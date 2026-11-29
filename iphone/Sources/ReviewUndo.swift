import SwiftUI
import UIKit

private struct ReviewShakeActionKey: EnvironmentKey {
    static let defaultValue: (() -> Void)? = nil
}

extension EnvironmentValues {
    var onReviewShake: (() -> Void)? {
        get { self[ReviewShakeActionKey.self] }
        set { self[ReviewShakeActionKey.self] = newValue }
    }
}

/// Motion events start at the first responder. Only claim them after a practice answer.
private struct ReviewShake: UIViewRepresentable {
    let gradeID: UUID?
    let onShake: () -> Void

    final class Responder: UIView {
        var gradeID: UUID?
        var onShake: (() -> Void)?
        override var canBecomeFirstResponder: Bool { gradeID != nil }

        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window != nil, gradeID != nil { becomeFirstResponder() }
        }

        override func motionEnded(_ motion: UIEvent.EventSubtype, with event: UIEvent?) {
            if motion == .motionShake, gradeID != nil {
                onShake?()
            } else {
                super.motionEnded(motion, with: event)
            }
        }
    }

    func makeUIView(context: Context) -> Responder { Responder() }
    func updateUIView(_ view: Responder, context: Context) {
        view.onShake = onShake
        guard view.gradeID != gradeID else { return }
        view.gradeID = gradeID
        if gradeID == nil { view.resignFirstResponder() }
        else if view.window != nil { view.becomeFirstResponder() }
    }
    static func dismantleUIView(_ view: Responder, coordinator: ()) {
        view.onShake = nil
        view.resignFirstResponder()
    }
}

private struct ReviewUndo: ViewModifier {
    let gradeID: UUID?
    let perform: () -> Void
    @State private var confirm = false

    func body(content: Content) -> some View {
        let requestUndo = { if UIAccessibility.isShakeToUndoEnabled { confirm = true } }
        content
            .environment(\.onReviewShake, gradeID == nil ? nil : requestUndo)
            .background {
                ReviewShake(gradeID: gradeID, onShake: requestUndo)
                    .frame(width: 0, height: 0)
                    .alert("Undo last answer?", isPresented: $confirm) {
                        Button("Cancel", role: .cancel) {}
                        Button("Undo", action: perform)
                    }
            }
            .onChange(of: gradeID) { _, _ in confirm = false }
            .toolbar {
                Button(action: perform) {
                    Label("Undo last answer", systemImage: "arrow.uturn.backward")
                }
                .disabled(gradeID == nil)
            }
    }
}

extension View {
    func reviewUndo(_ gradeID: UUID?, perform: @escaping () -> Void) -> some View {
        modifier(ReviewUndo(gradeID: gradeID, perform: perform))
    }
}
