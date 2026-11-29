# donkie sync

The Mac publishes a compressed library with rendered cards, deck membership and media. Paired devices exchange incremental progress keyed by Anki card ID. A new practice session increments the card’s generation. Within a generation, completed cards stay completed and missed cards advance monotonically through the passes. A single SQLite database on the library volume stores progress and hashed device credentials.

## Deploy on Kubernetes

From this directory, with the intended cluster selected, apply the manifest and load the API source into its namespace.

```sh
kubectl apply -f edge.yaml
kubectl -n donkie-sync create configmap sync-api --from-file=server.py --dry-run=client -o yaml | kubectl apply -f -
kubectl -n donkie-sync rollout status deployment/edge
```

After changing the API code, restart the donkie deployment to load it. The API binds to loopback in the pod. Join the dedicated edge node to your Tailscale network and enable HTTPS for the sync endpoint.

```sh
kubectl -n donkie-sync exec deploy/edge -c edge -- tailscale --socket=/tmp/tailscaled.sock up --hostname=donkie-sync --accept-dns=false
kubectl -n donkie-sync exec deploy/edge -c edge -- tailscale --socket=/tmp/tailscaled.sock funnel --bg --https=443 http://127.0.0.1:8787
```

Provision a separate library per Mac profile. The following command returns its library ID and private owner token. Enter the HTTPS server address and token in **Tools → Configure donkie sync**, then use **Pair iPhone with donkie** for the phone. Only the owner can publish card content or generate a ten-minute, single-use pairing code. The paired phone can download content and exchange progress.

```sh
kubectl -n donkie-sync exec deploy/edge -c api -- python -B /app/server.py --create-library
```

The two persistent volumes contain the library and Tailscale node state. Both must survive pod replacement. The manifest requests storage from the cluster’s default storage class. The HTTP health check is public. Access to library content and progress requires a bearer token.
