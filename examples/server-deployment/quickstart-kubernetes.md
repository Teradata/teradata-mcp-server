# Quickstart — Kubernetes

This guide deploys the **Teradata MCP server** on any Kubernetes cluster (AKS, EKS, GKE, or a local cluster such as Docker Desktop or kind) using the manifests in [`kubernetes/`](kubernetes/). The server runs with the `streamable-http` transport behind a private `ClusterIP` Service. You can then expose it over HTTPS with an Ingress.

> Basic deployment example. Review the [Security guide](../../docs/server_guide/SECURITY.md) before exposing the server to users.

For Azure, see also [quickstart-azure.md](quickstart-azure.md) (Azure Container Apps, or AKS with this guide).

---

## 0) Prerequisites

- A Kubernetes cluster and `kubectl` configured for it (`kubectl get nodes` works).
- A container registry that your cluster can pull from.
- Docker, to build the image.
- Network access from the cluster to your Teradata system on **TCP 1025**. If your database uses an IP allowlist, add your cluster's outbound (egress) IP address.

---

## 1) What gets deployed

```
examples/server-deployment/kubernetes/
├─ kustomization.yaml      # ties the resources together, sets the image
├─ namespace.yaml          # namespace "teradata-mcp"
├─ deployment.yaml         # the MCP server (1 replica, non-root, read-only root filesystem)
├─ service.yaml            # ClusterIP Service on port 8001
├─ secret.example.yaml     # shape of the Secret holding DATABASE_URI (not applied)
└─ ingress.example.yaml    # optional HTTPS Ingress example (not applied)
```

The Deployment:
- runs as the non-root `appuser` (UID 1000) from the repository Dockerfile, with a read-only root filesystem and all Linux capabilities dropped,
- reads `DATABASE_URI` from a Secret, so credentials are not stored in the manifests,
- uses TCP probes on port 8001 (a plain `GET /mcp/` returns HTTP 400 by design, so an HTTP probe would always fail),
- logs to stdout only (`NO_FILE_LOGS=1`), so `kubectl logs` shows everything.

---

## 2) Build and push the image

Build the image from the root of this repository and push it to your registry:

```bash
REGISTRY=myregistry.example.com        # <-- your registry
TAG=0.2.8                              # <-- any tag, e.g. the server version

docker build -t $REGISTRY/teradata-mcp-server:$TAG .
docker push $REGISTRY/teradata-mcp-server:$TAG
```

> The Dockerfile builds a `linux/amd64` image. Run it on amd64 (x86-64) nodes. On arm64 nodes the pod fails with `exec format error`.

Then set the image in [`kubernetes/kustomization.yaml`](kubernetes/kustomization.yaml):

```yaml
images:
  - name: teradata-mcp-server
    newName: myregistry.example.com/teradata-mcp-server   # <-- your registry
    newTag: "0.2.8"                                       # <-- your tag
```

If your registry needs credentials, create an image pull secret and reference it in the Deployment (`imagePullSecrets`). Managed clusters can usually be granted pull access directly (for example AKS with `--attach-acr`).

---

## 3) Create the namespace and the database Secret

```bash
cd examples/server-deployment/kubernetes

kubectl apply -f namespace.yaml

kubectl -n teradata-mcp create secret generic teradata-mcp-server \
  --from-literal=DATABASE_URI='teradata://USER:PASS@HOST:1025/DEFAULT_DB'   # <-- update
```

Using `kubectl create secret` keeps the password out of files and out of git. [`secret.example.yaml`](kubernetes/secret.example.yaml) only documents the expected shape.

> **Passwords with special characters:** write the password as-is. Percent-encoding (for example `%40` for `@`) is **not** decoded by the server. `@` and `:` work unencoded, but a password containing `/`, `?` or `#` cannot be used in `DATABASE_URI`.

---

## 4) Deploy

```bash
kubectl apply -k .
kubectl -n teradata-mcp rollout status deployment/teradata-mcp-server
```

Check the logs:

```bash
kubectl -n teradata-mcp logs deployment/teradata-mcp-server
```

You should see `Database connection pool warmed up successfully` followed by `Uvicorn running on http://0.0.0.0:8001`.

If you see `Database connection pool warm-up failed`, the server still starts, but it cannot reach the database. Check `DATABASE_URI`, the network path and the allowlist.

---

## 5) Test the server

Forward the Service to your workstation:

```bash
kubectl -n teradata-mcp port-forward service/teradata-mcp-server 8001:8001
```

In a second terminal:

```bash
curl -i http://localhost:8001/mcp/
```

An `HTTP/1.1 400 Bad Request` with `"Missing session ID"` in the JSON body means that the MCP endpoint is up: a plain GET is not a valid MCP request.

To run a real MCP handshake:

```bash
curl -s http://localhost:8001/mcp/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

The response contains `"serverInfo":{"name":"teradata-mcp-server", ...}`.

While the port-forward is running, you can connect a client to `http://localhost:8001/mcp/`, for example Claude Desktop through `mcp-remote`:

```json
{
  "mcpServers": {
    "teradata_mcp_k8s": {
      "command": "npx",
      "args": ["mcp-remote", "http://localhost:8001/mcp/", "--allow-http"]
    }
  }
}
```

---

## 6) Expose the server over HTTPS (optional)

To give users access without a port-forward, put an Ingress with TLS in front of the Service. [`ingress.example.yaml`](kubernetes/ingress.example.yaml) is an example for the ingress-nginx controller with a TLS certificate stored in the Secret `teradata-mcp-server-tls` (for example issued by cert-manager). Adapt the host, class and annotations to your controller, then:

```bash
kubectl apply -f ingress.example.yaml
```

Clients then use `https://<your-host>/mcp/`.

Before exposing the server, decide how users authenticate. See the [Security guide](../../docs/server_guide/SECURITY.md). For example, `AUTH_MODE=basic` sends database credentials in a header, so only use it over HTTPS. To set extra settings, add them to the `env` section of [`deployment.yaml`](kubernetes/deployment.yaml). All settings are listed in the [Configuration guide](../../docs/server_guide/CONFIGURATION.md).

---

## 7) Scaling

Keep **one replica**, and give it more CPU and memory if needed (`resources` in [`deployment.yaml`](kubernetes/deployment.yaml)).

The `streamable-http` transport keeps MCP sessions in the memory of the pod that created them. A request with a session id that another pod issued is rejected with `404 Session not found`. With several replicas behind a round-robin Service, clients would fail at random.

Running more than one replica requires that every request of a session reaches the same pod (sticky routing). How to set this up depends on your ingress or load balancer, and it is not covered by this example.

For the same reason, restarting the pod (for example during an update) ends the open sessions. Clients must reconnect.

---

## 8) Operations

```bash
# Update to a new image: change newTag in kustomization.yaml, then
kubectl apply -k .

# Change the database connection
kubectl -n teradata-mcp create secret generic teradata-mcp-server \
  --from-literal=DATABASE_URI='teradata://USER:PASS@HOST:1025/DEFAULT_DB' \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n teradata-mcp rollout restart deployment/teradata-mcp-server

# Logs
kubectl -n teradata-mcp logs -f deployment/teradata-mcp-server

# Remove everything (namespace, Secret included)
kubectl delete namespace teradata-mcp
```

---

## 9) Troubleshooting

- **Pod restarts during startup, or is never Ready**: the server opens port 8001 only after it has tried to connect to the database. The startup probe allows 2 minutes for this. Check the logs for the warm-up result and the network path to TCP 1025.
- **`ImagePullBackOff`**: the cluster cannot pull the image. Check the image name and tag in `kustomization.yaml` and the registry credentials.
- **`exec format error`**: the node is arm64. Use amd64 nodes (see step 2).
- **`Failed to initialize cache at /home/appuser/.cache/uv ... Read-only file system`**: the container runs the image's default command (`uv run ...`). Keep `command: ["teradata-mcp-server"]` in `deployment.yaml`.
- **Login fails although the password is right**: see the note about special characters in step 3.
- **Clients fail randomly with `Session not found`**: more than one replica is running. See step 7.
