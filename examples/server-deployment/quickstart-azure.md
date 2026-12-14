# Quickstart — Azure (Container Apps or AKS)

This guide deploys the **Teradata MCP server** on Azure with the `streamable-http` transport. There are two options:

| Option | Best for | HTTPS | You manage |
|---|---|---|---|
| **A. Azure Container Apps** *(recommended to start)* | A single server endpoint with minimal operations | Automatic, on a `*.azurecontainerapps.io` URL | Almost nothing |
| **B. Azure Kubernetes Service (AKS)** | Teams that already run Kubernetes | Through your Ingress | The cluster |

> Basic deployment example. Review the [Security guide](../../docs/server_guide/SECURITY.md) before exposing the server to users.

---

## 0) Prerequisites

- An Azure subscription, and the [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli), logged in with `az login`.
- Docker, to build the image.
- A clone of this repository. Run the commands below from its root directory.
- A Teradata system reachable from Azure on **TCP 1025**. If your database uses an IP allowlist, you will need to add the outbound IP address of your Azure resources (see [Network access to the database](#network-access-to-the-database)).

Set the names used in the rest of this guide:

```bash
RESOURCE_GROUP=teradata-mcp-rg
LOCATION=eastus
ACR_NAME=tdmcp$RANDOM                  # globally unique, 5-50 letters and digits only
IMAGE=teradata-mcp-server:0.2.8        # any tag, e.g. the server version
DATABASE_URI='teradata://USER:PASS@HOST:1025/DEFAULT_DB'   # <-- update
```

> **Passwords with special characters:** write the password as-is. Percent-encoding (for example `%40` for `@`) is **not** decoded by the server. `@` and `:` work unencoded, but a password containing `/`, `?` or `#` cannot be used in `DATABASE_URI`.

---

## 1) Create a resource group and a container registry

```bash
az group create --name $RESOURCE_GROUP --location $LOCATION

az acr create --name $ACR_NAME --resource-group $RESOURCE_GROUP --sku basic
```

## 2) Build and push the image

```bash
az acr login --name $ACR_NAME

docker build -t $ACR_NAME.azurecr.io/$IMAGE .
docker push $ACR_NAME.azurecr.io/$IMAGE
```

> You can also build in Azure without local Docker: `az acr build --registry $ACR_NAME --image $IMAGE --file Dockerfile .`. Note that Microsoft has [paused ACR Tasks runs for Azure free credits](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-tasks-overview), so on a free-credit subscription use the Docker commands above.

Now continue with **option A** or **option B**.

---

## Option A — Azure Container Apps

### A1) Install the extension and register the providers

```bash
az extension add --name containerapp --upgrade
az provider register --namespace Microsoft.App
az provider register --namespace Microsoft.OperationalInsights
```

### A2) Create an identity to pull the image

A user-assigned managed identity pulls the image from your registry, so no registry password is stored. The CLI grants it the `AcrPull` role on the registry when you create the app.

```bash
az identity create --name teradata-mcp-identity --resource-group $RESOURCE_GROUP

IDENTITY_ID=$(az identity show --name teradata-mcp-identity --resource-group $RESOURCE_GROUP --query id --output tsv)
```

> If the app later fails to pull the image with an authentication error, check that the registry accepts managed identity tokens: `az acr config authentication-as-arm show -r $ACR_NAME` must report `enabled`. See [Azure Container Apps image pull with managed identity](https://learn.microsoft.com/en-us/azure/container-apps/managed-identity-image-pull).

### A3) Create the Container Apps environment

```bash
az containerapp env create \
  --name teradata-mcp-env \
  --resource-group $RESOURCE_GROUP \
  --location $LOCATION
```

### A4) Create the container app

```bash
az containerapp create \
  --name teradata-mcp-server \
  --resource-group $RESOURCE_GROUP \
  --environment teradata-mcp-env \
  --image $ACR_NAME.azurecr.io/$IMAGE \
  --registry-server $ACR_NAME.azurecr.io \
  --user-assigned $IDENTITY_ID \
  --registry-identity $IDENTITY_ID \
  --ingress external \
  --target-port 8001 \
  --command teradata-mcp-server \
  --secrets database-uri="$DATABASE_URI" \
  --env-vars DATABASE_URI=secretref:database-uri MCP_TRANSPORT=streamable-http MCP_HOST=0.0.0.0 MCP_PORT=8001 PROFILE=all LOGGING_LEVEL=INFO NO_FILE_LOGS=1 \
  --cpu 0.5 --memory 1.0Gi \
  --min-replicas 1 --max-replicas 1
```

Notes on these settings:
- The database URI is stored as a Container Apps **secret** and is passed to the server through `secretref:`, so it is not visible in the app's environment variables.
- `--min-replicas 1` keeps the server running. With scale-to-zero, each first request would wait for a cold start (the server connects to the database before it accepts requests).
- `--max-replicas 1`: the `streamable-http` transport keeps MCP sessions in the memory of the replica that created them. A request that reaches another replica is rejected with `404 Session not found`. Scale up with `--cpu`/`--memory` instead of adding replicas.
- `--command teradata-mcp-server` runs the installed server directly instead of the image's default `uv run` command, as in the Docker Compose example.

### A5) Test the endpoint

```bash
FQDN=$(az containerapp show --name teradata-mcp-server --resource-group $RESOURCE_GROUP \
  --query properties.configuration.ingress.fqdn --output tsv)

curl -i https://$FQDN/mcp/
```

An `HTTP/1.1 400 Bad Request` with `"Missing session ID"` in the JSON body means that the MCP endpoint is up: a plain GET is not a valid MCP request.

Check the logs for the database connection:

```bash
az containerapp logs show --name teradata-mcp-server --resource-group $RESOURCE_GROUP --follow
```

You should see `Database connection pool warmed up successfully`. If you see `Database connection pool warm-up failed`, the server cannot reach the database: see [Network access to the database](#network-access-to-the-database).

### A6) Connect your clients

The server URL is `https://<FQDN>/mcp/`. In Claude Desktop, add it as a custom connector (**Settings > Connectors > Add Custom Connector**), or use `mcp-remote`:

```json
{
  "mcpServers": {
    "teradata_mcp_azure": {
      "command": "npx",
      "args": ["mcp-remote", "https://<FQDN>/mcp/"]
    }
  }
}
```

For Visual Studio Code, follow the [http setup instructions](../../docs/client_guide/Visual_Studio_Code.md#Add-the-http-server-in-VS-Code).

### A7) Secure the endpoint

With `--ingress external`, the URL is reachable from the internet. Before sharing it:
- choose how users authenticate: see the [Security guide](../../docs/server_guide/SECURITY.md) (for example `AUTH_MODE=basic`, which validates the database credentials that each user sends),
- and/or limit the source IP addresses with [Container Apps IP restrictions](https://learn.microsoft.com/en-us/azure/container-apps/ip-restrictions).

To add or change settings later:

```bash
az containerapp update --name teradata-mcp-server --resource-group $RESOURCE_GROUP \
  --set-env-vars AUTH_MODE=basic
```

### A8) Update the image

```bash
docker build -t $ACR_NAME.azurecr.io/teradata-mcp-server:<new-tag> .
docker push $ACR_NAME.azurecr.io/teradata-mcp-server:<new-tag>

az containerapp update --name teradata-mcp-server --resource-group $RESOURCE_GROUP \
  --image $ACR_NAME.azurecr.io/teradata-mcp-server:<new-tag>
```

The new revision starts a new server process, so open MCP sessions end and clients must reconnect.

---

## Option B — Azure Kubernetes Service (AKS)

### B1) Create a cluster that can pull from your registry

```bash
az aks create \
  --resource-group $RESOURCE_GROUP \
  --name teradata-mcp-aks \
  --node-count 1 \
  --generate-ssh-keys \
  --attach-acr $ACR_NAME

az aks get-credentials --resource-group $RESOURCE_GROUP --name teradata-mcp-aks
kubectl get nodes
```

`--attach-acr` lets the cluster pull from your registry, so no image pull secret is needed.

### B2) Deploy with the Kubernetes manifests

Follow the [Kubernetes quickstart](quickstart-kubernetes.md) from **step 2** (skip the build: the image is already pushed). In `kubernetes/kustomization.yaml`, set:

```yaml
images:
  - name: teradata-mcp-server
    newName: <ACR_NAME>.azurecr.io/teradata-mcp-server   # <-- your registry
    newTag: "0.2.8"                                      # <-- your tag
```

To expose the server over HTTPS, use an Ingress controller with a TLS certificate as described in step 6 of the Kubernetes quickstart.

---

## Network access to the database

The MCP server connects to Teradata on **TCP 1025**. If your database (for example VantageCloud) only accepts connections from an allowlist, add the outbound IP address of your Azure resources:

- **Container Apps**: outbound IP addresses [can change over time](https://learn.microsoft.com/en-us/azure/container-apps/networking). For a stable address, use an environment with workload profiles and a NAT gateway, as described in that page.
- **AKS**: by default, egress uses a public IP of the cluster's load balancer. See [AKS outbound types](https://learn.microsoft.com/en-us/azure/aks/egress-outboundtype) for NAT gateway and other options.

---

## Clean up

Delete everything created by this guide:

```bash
az group delete --name $RESOURCE_GROUP
```
