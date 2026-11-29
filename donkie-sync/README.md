# donkie sync

Each Google account has a private library identified by Google's stable account ID. The Mac publishes an editable Anki collection with media and a smaller rendered library for iPhone. A new Mac profile can download the editable collection. Both clients exchange incremental grades by card ID. The server also stores undo history for each account and study deck. Each client caches the history and queues offline changes until its next sync. Completed cards stay completed within a session, and restarting a deck increments its practice generation.

Clients open the system browser to sign in with Google. The service requests only OpenID and verified email, validates the browser state and cookie, then exchanges a single-use code with the initiating app using PKCE. The app keeps an individual revocable session in its device keychain. The server stores session hashes and expirations. Google credentials stay on the server. Upon first sign-in a new account gets an empty library. An administrator migrating an existing library can first reserve its ID for the owner's verified email in the `reserved_accounts` table. After that first sign-in, the library follows the Google account ID. Linked accounts require Google sign-in on every device.

## Incremental sync

The first Mac publication creates a recovery snapshot. The server seeds a private SQLite catalog from the snapshot and serves compressed deck summaries, ordered card IDs, rendered sides and individual media files. A Mac compares its collection with its last acknowledged native snapshot and commits changed records, deck membership and media references together. Each commit has a base revision and a digest so retries are idempotent. A second Mac applies subsequent revisions to a staged collection before swapping it into place. A fresh Mac can study using the cloud deck picker during its initial editable restore.

The iPhone keeps existing build 4 downloads. A fresh installation loads deck summaries, fetches the first cards when a deck opens, and fills the selected deck’s offline cache while the app is open. The Account menu can download all decks. Progress uses the same stable Anki card IDs across cached, streamed and native sessions.

## Deploy on Kubernetes

Create a Google Auth Platform web client with the HTTPS redirect URI `https://YOUR-SYNC-HOST/auth/google/callback`. Configure its audience in Google Cloud. Save the Google client JSON privately. The server uses the first redirect URI in that file. For a different host, update the sync endpoint in both client builds. From this directory, load the service and its configuration into the intended cluster.

```sh
kubectl apply -f edge.yaml
kubectl -n donkie-sync create secret generic google-oauth --from-file=google.json=/private/path/client.json --dry-run=client -o yaml | kubectl apply -f -
kubectl -n donkie-sync create configmap sync-api --from-file=server.py --from-file=google_login.py --from-file=incremental.py --from-file=review_history.py --dry-run=client -o yaml | kubectl apply -f -
kubectl -n donkie-sync rollout status deployment/edge
```

After changing the API code, restart the donkie deployment to load it. The API binds to loopback in the pod. Join the dedicated edge node to your Tailscale network and enable HTTPS for the sync endpoint.

```sh
kubectl -n donkie-sync exec deploy/edge -c edge -- tailscale --socket=/tmp/tailscaled.sock up --hostname=donkie-sync --accept-dns=false
kubectl -n donkie-sync exec deploy/edge -c edge -- tailscale --socket=/tmp/tailscaled.sock funnel --bg --https=443 http://127.0.0.1:8787
```

In **Tools → Sign in with Google** on the Mac, choose the account that owns the collection. For an existing cloud collection, use an empty profile on a new Mac. Select the same account on the phone. The first download includes offline media. A Mac profile stays bound to its original library when signed out. Sign in from a separate profile to use another account.

The two persistent volumes contain the library and Tailscale node state. Both must survive pod replacement. The manifest requests 12 GiB from the default storage class. The service enforces the same upload budget on shared local-path storage. Set `DONKIE_MAX_STORAGE_BYTES` to match a different volume size. The HTTP health check is public. Access to library content and progress requires a bearer token.
