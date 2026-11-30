# donkie for iPhone

On the Mac, choose **Tools → Sign in with Google**. On the iPhone, tap **Sign in with Google**, choose the same account, then tap **Return to donkie**. Open a deck as soon as its name appears. donkie fetches the first cards and the media needed to show them, then caches the rest of that deck while the app is open. To prepare every deck for offline study, choose **Account → Download all decks for offline study** and wait for **All decks available offline**.

Tap the arrow beside a parent deck to show or hide its subdecks. Tap a deck name to study it, including its descendants. Search finds decks inside collapsed branches.

Tap anywhere in the study area to reveal the answer. Once it is visible, tap the left half for **Wrong** or the right half for **Right**. The same gestures work with a mouse on Mac. Card controls, scrolling, and the grading buttons remain available.

Create and edit decks on the Mac. The Mac publishes active cards, subdecks and their local media to the account’s library. Both devices exchange practice progress automatically while open. To sync immediately, choose **Tools → Sync donkie now** on the Mac or tap **Sync now** on the iPhone.

**New** counts unseen cards, **Learning** counts cards seen and still in progress, and **Done** counts cards marked correct. **Wrong** moves a card to the next pass. **Right** completes it for this session. You finish the whole first pass before any misses return. Shake your iPhone or tap the undo arrow to return directly to the previous question. Undo remembers successive answers separately for each deck, including after relaunch. Synced decks share their history with your Mac, and offline imports save it on this iPhone. Starting the deck again after completion resets its counts on both devices.

You can also use **Export for iPhone** to transfer an offline snapshot through Files or AirDrop. When you sign in later, donkie can carry over an imported deck’s progress if its name, card order and rendered cards still match the Mac deck. Other snapshots remain available for separate offline practice.

## Build and test

Open `AnkiPractice.xcodeproj` in Xcode and run the **AnkiPractice** scheme on an iPhone running iOS 17 or later, or on an iPhone simulator. For a device build, select your development team in Signing & Capabilities. Use **Product → Test** to verify opening a deck, restarting the app during practice, passing through misses, and starting a new session. The Xcode project is checked in. Regenerate it with `xcodegen generate` if you change `project.yml`.

The desktop application uses the upstream Anki build command, `just run`, from the root of the repository.

## Release versions

The iPhone and Mac apps share `qt/installer/donkie.xcconfig`. Set `MARKETING_VERSION` to `major.minor.patch`. Increment the patch for a fix, the minor for compatible new features, and the major for breaking changes. Increment `CURRENT_PROJECT_VERSION` for every distributed build, including a rebuild of the same release. Both apps use these values directly. The upstream Anki version is tracked separately.
