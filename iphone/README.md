# Anki Practice for iPhone

Open a deck in the Mac fork and choose **Export for iPhone**. Transfer the resulting `.ankipractice` file through Files or AirDrop and open it in **Anki Practice**. Each export includes a snapshot of the selected deck and its subdecks, with rendered cards and local media. The phone stores the imported deck and its progress locally.

**Show answer** reveals the card. **Wrong** saves it for the next pass. **Right** removes it from the session. Leaving a deck or closing the app saves your place. After completing a deck, **Practice again** starts a new first pass. Export a fresh copy after editing cards on the Mac. Each export has its own progress.

The Mac fork uses the normal **Study Now** button. It includes active cards regardless of due date or daily limit and saves practice progress beside the collection in a separate SQLite file. On both devices, new cards appear first and each later pass contains only the previous pass’s misses.

## Build and test

Open `AnkiPractice.xcodeproj` in Xcode and run the **AnkiPractice** scheme on an iPhone running iOS 17 or later, or on an iPhone simulator. For a device build, select your development team in Signing & Capabilities. Use **Product → Test** to verify opening a deck, restarting the app during practice, passing through misses, and starting a new session. The Xcode project is checked in. Regenerate it with `xcodegen generate` if you change `project.yml`.

The desktop application uses the upstream Anki build command, `just run`, from the root of the repository.
