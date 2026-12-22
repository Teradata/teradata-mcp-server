# Security Configuration

> **📍 Navigation:** [Documentation Home](../README.md) | [Server Guide](../README.md#-server-guide) | [Getting started](GETTING_STARTED.md) | [Architecture](ARCHITECTURE.md) | [Installation](INSTALLATION.md) | [Configuration](CONFIGURATION.md) | [<u>**Security**</u>](SECURITY.md) | [Customization](CUSTOMIZING.md) | [Client Guide](../client_guide/CLIENT_GUIDE.md)

All database tool calls are traced using [Teradata DBQL](https://docs.teradata.com/r/Enterprise_IntelliFlex_VMware/Database-Administration/Tracking-Query-Behavior-with-Database-Query-Logging-Operational-DBAs), and the MCP server implements query banding by default.

We enable several mechanisms to manage database access (and RBAC policies):
- Service Account (recommended for general use): The MCP server uses a [Permanent proxy user](https://docs.teradata.com/r/Enterprise_IntelliFlex_VMware/SQL-Data-Control-Language/Statement-Syntax/GRANT-CONNECT-THROUGH/CONNECT-THROUGH-Usage-Notes/GRANT-CONNECT-THROUGH-Trusted-Sessions-and-User-Types/Permanent-Proxy-Users) to assume the privileges of the client user using their own database user. Requires user identification.
- Application user (best for application-specific deployments): a single database user is dedicated to the MCP Server instance. :warning: If no authentication is enabled, any user reaching the server inherits application user privileges.

We enable several mechanisms to authenticate to the server:
- No authentication (AUTH_MODE=none)
- Basic (AUTH_MODE=basic): accepts either `Authorization: Basic base64(user:secret)` **or** `Authorization: Bearer <jwt>`; the server validates either a password-based DB login (LDAP/KRB5) or a JWT DB login (LOGMECH=JWT) and then proxies as the validated user.
- OAuth (verify) (AUTH_MODE=oauth): verifies an OIDC JWT via JWKS (offline) and proxies as the mapped user.
- OAuth (introspect) (AUTH_MODE=oauth_introspect): verifies JWT via JWKS **and** calls the IdP's token introspection endpoint to ensure the token is active before proxying.

## Tracing Tool Calls

By default, all tool calls are identified in the Teradata database with [QueryBand](https://docs.teradata.com/r/Enterprise_IntelliFlex_VMware/Database-Administration/Managing-Database-Resources-Operational-DBAs/Managing-Sessions-and-Transactions-with-Query-Banding/Finding-the-Origin-of-a-Query-Using-Query-Bands).

Example of output in `dbc.qrylog.QueryBand`:

`=T> APPLICATION=teradata-mcp-server;PROCESS_ID=myserver:58488;TOOL_NAME=base_databaseList;REQUEST_ID=06c782e231484316b4caa500194d539c;SESSION_ID=06c782e231484316b4caa500194d539c;USER_AGENT=node;AUTH_SCHEME=Bearer;AUTH_HASH=b7ca7936a723;`

The following parameters are included in the query band for each tool call:

| Key         | Description                                                                                     | Source                                                                                      |
|-------------|-------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------|
| APPLICATION | Name of the calling application (e.g., `teradata-mcp-server`)                                   | FastMCP server name (`mcp.name`)                                                            |
| PROFILE     | Profile or role associated with the server instance (if available)                             | Selected profile for the server process                                                     |
| PROCESS_ID  | Identifier for the process making the request                                                 | Hostname + process ID                                                                       |
| TOOL_NAME   | Name of the tool or API endpoint invoked                                                      | Current tool name                                                                           |
| REQUEST_ID  | Unique identifier for the request                                                             | FastMCP request context ID (or UUID fallback)                                              |
| SESSION_ID  | FastMCP session ID (or request_id fallback)                                                  | FastMCP session ID (or request_id fallback)                                                |
| TENANT      | Tenant or customer identifier (if applicable)                                                 | Header (`x-td-tenant` / `x-tenant`)                                                        |
| CLIENT_IP   | IP address of the client making the request                                                   | Header (`x-forwarded-for`), if provided                                                    |
| USER_AGENT  | User agent string from the client                                                             | Header (`user-agent`)                                                                       |
| AUTH_SCHEME | Authentication scheme used (e.g., `Basic`, `Bearer` in AUTH_MODE=basic; `Bearer` in AUTH_MODE=oauth and AUTH_MODE=oauth_introspect). | Header (`authorization` scheme)                                                            |
| AUTH_HASH   | Hashed value representing the authentication credential or token                              | SHA-256 hash of the authorization token                                                    |

Admins may optionally enable an additional QueryBand key such as `AUTH_VALIDATION=verify|introspect` to differentiate between OAuth verification and introspection modes in DBQL.

Usage example:

```sql
select  getQueryBandValue(QueryBand, 0, 'TOOL_NAME'), username, count(1) request_cnt, avg(elapsedTime) elapsedTime_avg
from dbc.qrylog
where getQueryBandValue(QueryBand, 0, 'APPLICATION')= 'teradata-mcp-server'
and StartTime (date)=current_date
group by 1,2 order by 3 desc
```

| Tool Name                  | User       | Requests | Avg Elapsed Time   |
|----------------------------|------------|----------|--------------------|
| dba_resusageSummary         | DEMO_USER  | 23       | 0:00:00.001304     |
| dba_systemSpace             | DEMO_USER  | 10       | 0:00:00.000000     |
| base_readQuery              | DEMO_USER  | 9        | 0:00:00.001111     |
| base_tablePreview           | DEMO_USER  | 8        | 0:00:00.001250     |
| base_tableList              | DEMO_USER  | 7        | 0:00:00.000000     |

## Database Access

The server connects the database with the user provided in the `database_uri` string and initiates a connection pool.

You can chose to either: 
- Request end users to authenticate using their database credentials and use their identity for database access (**Service Account** pattern with server authentication enabled) or 
- Directly use the server database access without end-user authentication (**Application User** pattern with no authentication enabled).

### Service Account

This method ensures each end-user accesses data using their own database credentials and permissions, preserving all existing Role-Based Access Control (RBAC) policies and row-level security rules. 

This requires you to create a proxy user for the MCP Server in advance, and associate existing database users so the MCP Server user can assume their identity. 
This needs to be associated with a user authentication mechanism (see next section) so the server validates the identity of the end user when a session begins. 

Here is how you can do it:

Create a proxy user for the MCP Server
```SQL
CREATE USER mcp_svc AS 
    PASSWORD = mcp_svc
    ,PERM = 10e9  -- Adjust as needed
    ,SPOOL = 10e9  -- Adjust as needed
    ,ACCOUNT = 'service_account';
```

If you use a system admin user to manage users and roles, make sure that it has CTCONTROL rights on the proxy user
```SQL
GRANT CTCONTROL ON mcp_svc TO sysdba WITH GRANT OPTION;
```

Proxy sessions use the user’s default role. You can specify roles using the `WITH ROLE` option. 
For more details, see [GRANT CONNECT THROUGH documentation](https://docs.teradata.com/r/Enterprise_IntelliFlex_VMware/SQL-Data-Control-Language/Statement-Syntax/GRANT-CONNECT-THROUGH).

```SQL
GRANT CONNECT THROUGH mcp_svc
  TO PERMANENT demo_user WITHOUT ROLE;
  --, PERMANENT alice   WITHOUT ROLE --Additional users here
```

This server **always** executes via the service account (proxy user). End-user credentials or tokens are only used to authenticate the caller; queries are executed via the service account with `PROXYUSER=<user>` in the session query band.

Now you can use this proxy user as the MCP Server database connection, e.g.:

```sh
export DATABASE_URI="teradata://mcp_svc:mcp_svc@yourteradatasystem.teradata.com:1025"
uv run teradata-mcp-server --mcp_transport streamable-http --mcp_port 8001 --auth_mode Basic
```

**User authentication**

The server will rely on the defined user authentication mechanism (see next section) to validate the user identity as the MCP session begins (or when credentials are updated) before any tool queries are issued wit the proxy user on the end-user's behalf. 

:warning: **DEV ONLY** — You can also use the `X-Assume-User` header to pass the database user name to impersonate for your session. This is honored **only** when `AUTH_MODE=none` and designed for testing purposes.

### Application User

This is the default mode for the MCP server. This deployment method has the lowest database overhead and is optimal for high-throughput / low-latency applications.

:white_check_mark: Ideal for application-specific instantiation with demanding SLAs.  
- Consider co-locating the server deployment with the application (as well as stdio-based communication)  
- If exposed over a network interface (e.g., streamable HTTP, SSE), implement sufficient network filtering and overlaying authentication mechanisms.

:warning: If no authentication is enabled, any user accessing the MCP Server instance may have access with the privileges of the application user.

Example: server execution co-located  with Claude Desktop and communication over stdio (defined in `claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "teradata": {
      "command": "uv",
      "args": [
        "--directory",
        "<PATH_TO_DIRECTORY>/teradata-mcp-server",
        "run",
        "teradata-mcp-server"
      ],
      "env": {
        "DATABASE_URI": "teradata://<USERNAME>:<PASSWORD>@<HOST_URL>:1025/<USERNAME>",
        "MCP_TRANSPORT": "stdio"
      }
    }
  }
```

Example starting the server over Streamable HTTP, with a dedicated database user:

```sh
export DATABASE_URI="teradata://mcp_applicationuser:mcp_applicationuser_password@yourteradatasystem.teradata.com:1025"
uv run teradata-mcp-server --mcp_transport streamable-http --mcp_port 8001
```

## Authentication

Overview of Authentication Patterns

We support multiple authentication mechanisms, ranging from simple static credentials to full OAuth2 flows.
The following patterns are available, and selectable via an AUTH_MODE server setting.

 - No Authentication (AUTH_MODE=none): No credentials required – open access.
 - Basic Authentication (AUTH_MODE=basic): Uses HTTP Basic Auth with a username and password or Bearer token. The server validates the credentials from the database at the session initiation.
 - OAuth (verify) (AUTH_MODE=oauth): Uses Bearer token with OIDC JWT verification via JWKS and user mapping.
 - OAuth (introspect) (AUTH_MODE=oauth_introspect): Uses Bearer token with OIDC JWT verification via JWKS, plus token introspection call to IdP to confirm token active status.

Basic authentication provides a simple way to manage server and data access with minimal setup, leveraging your existing database authentication mechanisms. This can include classic password-based logins as well as OAuth-based JWT database authentication, even though the MCP server itself does not directly interact with the OAuth flow (the client and database perform that validation).

Oauth modes enable you to integrate the MCP server directly with your enterprise SSO/OAuth2 systems  actively verify user access rights. 
For example, if using Keycloak or another OpenID Connect provider, a user could obtain an access token (via login outside the MCP server) and present it to the MCP server; the server will check the token’s signature and metadata. 

### Basic mode details

:warning: **FEATURE CURRENTLY IN BETA**
:warning: This will send your user database credentials over the network: ensure you use HTTPS encryption ([example here](../../examples/server-deployment/quickstart-aws.md#8-configure-https-with-caddy)).

In `AUTH_MODE=basic`, the server accepts either `Basic` or `Bearer` headers.

- If `Basic`, it decodes `user:secret`. By default, it attempts password-based validation (LDAP/KRB5). If configured to use JWT-in-password, it performs a Teradata JWT DB login using `secret` as the JWT.
- If `Bearer`, it treats the token as a JWT for Teradata JWT DB validation.
- On successful validation, the server sets `PROXYUSER=<principal>` and executes via the service account.

Claude Desktop example for Basic user:pass:

```json
{
  "mcpServers": {
    "teradata_basic": {
      "command": "npx",
      "args": ["mcp-remote", "http://localhost:8001/mcp/", "--header", "Authorization: Basic ${BASIC_AUTH}"],
      "env": { "BASIC_AUTH": "dXNlcjpwYXNzd29yZA==" }
    }
  }
}
```
The expected BASIC_AUTH token is the database user:password string encoded in Base64. 
Eg. run `printf "demo_user:demo_password" | base64` to generate the string using your database user name and password values.

Claude Desktop example for Basic with JWT in password (or Bearer):

```json
{
  "mcpServers": {
    "teradata_jwt": {
      "command": "npx",
      "args": ["mcp-remote", "http://localhost:8001/mcp/", "--header", "Authorization: Bearer ${JWT_TOKEN}"],
      "env": { "JWT_TOKEN": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..." }
    }
  }
}
```

Visual Studio Code example of mcp.json file for Basic user:pass:

```
   "mcp": {
        "servers": {
            "teradata-http": {
                "type": "http",
                "url": "http://127.0.0.1:8001/mcp/",
                "headers": {"Authorization" : "Basic base64_string"}
            }
        }
    }
```

Visual Studio Code example of mcp.json file for JWT

```
   "mcp": {
        "servers": {
            "teradata-http": {
                "type": "http",
                "url": "http://127.0.0.1:8001/mcp/",
                "headers": {"Authorization" : "Bearer JWT_Token"}
            }
        }
    }
```

### OAuth mode details

:warning: **NOT IMPLEMENTED**

`AUTH_MODE=oauth` expects `Authorization: Bearer <JWT>` from a trusted IdP (e.g., Keycloak), verifies via JWKS (`iss`, `aud`, `exp`, `nbf`), maps a claim to the Teradata username, then proxies with `PROXYUSER`.

Example environment variables:

```sh
export OIDC_ISS="https://keycloak.example.com/auth/realms/myrealm"
export OIDC_AUD="my-client-id"
export OIDC_JWKS_URL="https://keycloak.example.com/auth/realms/myrealm/protocol/openid-connect/certs"
export USERMAP_STRATEGY="claim:preferred_username"
```

### OAuth introspection mode details

When `AUTH_MODE=oauth_introspect`, the server first performs JWKS verification (fast, cryptographic), then performs an HTTP POST to the IdP's **token introspection** endpoint to confirm `active=true`.

Pros and cons of the two OAuth modes:

- **Verify mode** (`oauth`): Low-latency and resilient to IdP outages since verification is done offline using JWKS. Suitable for most scenarios with JWT access tokens.
- **Introspection mode** (`oauth_introspect`): Adds immediate token revocation support and opaque token compatibility by querying the IdP's introspection endpoint, but introduces additional latency and dependency on IdP availability.

Configuration variables required for introspection mode:

```sh
export OIDC_INTROSPECT_URL="https://keycloak.example.com/realms/corp/protocol/openid-connect/token/introspect"
export OIDC_CLIENT_ID="teradata-mcp"
export OIDC_CLIENT_SECRET="<secret>"
# Optional timeouts
export OIDC_INTROSPECT_TIMEOUT_MS=2000
```

Notes:

- If tokens are opaque (non-JWT), JWKS verification is skipped and introspection is relied upon exclusively.
- It is recommended to use short access-token TTLs (5–10 min) even when using introspection to limit exposure.

## Reporting a Vulnerability

The teradata-mcp-server community takes security seriously.

We appreciate your efforts to responsibly disclose your findings and will make every effort to acknowledge your contribution.

To report a security issue, please use the GitHub Security Advisory ["Report a Vulnerability"](https://github.com/Teradata/teradata-mcp-server/security/advisories)

## Implementation Notes

### Security Architecture Overview

### Session Management

**Secure Session Cache:**
- **Thread-safe operations** using `threading.RLock()` to prevent race conditions
- **TTL expiration** with configurable timeout (default: 5 minutes via `AUTH_CACHE_TTL`)
- **Auth hash validation** prevents session hijacking by requiring matching authentication tokens
- **Automatic cleanup** of expired entries to prevent memory leaks
- **No authentication bypass** - cached sessions require valid authentication tokens

**Cache Security Properties:**
```python
# Cache entry requires both session ID AND auth hash to match
cached_principal = cache.get(session_id, auth_token_sha256)
```

### Input Validation

**Database Username Validation:**
For "Basic" database authentication method, the username format is validated: `[A-Za-z0-9_]{1,30}` (alphanumeric + underscore, 1-30 characters). Prevents injection attacks and ensures database compatibility

**Token Format Validation:**
- **Basic Auth**: Validates proper base64 encoding and colon presence for `user:password` format
- **JWT**: Validates three-part structure (`header.payload.signature`) before database validation
- **Early rejection** of malformed tokens reduces database load

### Authentication Rate Limiting

**Sliding Window Algorithm:**
- **Configurable limits**: Default 5 attempts per 60 seconds (`AUTH_RATE_LIMIT_ATTEMPTS`, `AUTH_RATE_LIMIT_WINDOW`)
- **Client identification**: Based on authentication token hash + IP address from `X-Forwarded-For`
- **Automatic reset**: Successful authentication clears the rate limit for that client
- **Thread-safe**: Uses `threading.RLock()` for concurrent request handling

**Rate Limiting Flow:**
```python
client_id = generate_client_id(auth_header, forwarded_for)
if not rate_limiter.is_allowed(client_id):
    raise RateLimitExceededError(retry_after_seconds)
```

### JWT validation in "Basic" mode:

**Database-Validated Authentication:**
If a JWT token is provided in "Basic" authentication mode, we rely on the database to validate it and retrieve the user identity (ie. database user name) and do not attempt to parse the JWT token in the server. This eliminates potential JWT impersonation attacks and leaves the authentication concern with the database implementation.

This is consistent with the Basic user:password authentication.

### Error Handling

**Exception Hierarchy:**
- `RateLimitExceededError`: Too many authentication attempts
- `InvalidUsernameError`: Username format validation failure  
- `InvalidTokenFormatError`: Token format validation failure
- `AuthValidationError`: Base class for all authentication validation errors

**Secure Error Responses:**
- **Generic error messages** prevent information disclosure
- **Structured logging** captures details without exposing sensitive data
- **Rate limit information** includes retry timing for legitimate clients

### Configuration Management

**Environment Variables:**
```bash
# Session cache configuration
AUTH_CACHE_TTL=300                    # Cache TTL in seconds (default: 5 minutes)

# Rate limiting configuration  
AUTH_RATE_LIMIT_ATTEMPTS=5            # Max attempts per window (default: 5)
AUTH_RATE_LIMIT_WINDOW=60             # Window size in seconds (default: 60)

# Database connection timeout for validation
AUTH_TIMEOUT=5                        # Validation timeout in seconds
```

### Performance Considerations

**Efficient Validation:**
- **Input validation first** - reject malformed requests before database calls
- **Session caching** - avoid repeated database validation for the same session
- **Connection pooling** - reuse database connections with `NullPool` for validation
- **Rate limiting on failures only** - successful authentication clears the limit

**Resource Management:**
- **Automatic connection cleanup** using context managers (`with engine.connect()`)
- **Memory-bounded cache** with TTL expiration
- **Background cleanup** of expired rate limit entries

### Security Testing

**Validation Coverage:**
- Session cache security (TTL, auth hash validation, thread safety)
- Input validation (usernames, JWT format, Basic token format)
- Rate limiting (sliding window, client identification, reset on success)
- Exception handling (specific error types, secure error messages)

### Threat Model Coverage

**Mitigated Attack Vectors:**
- ✅ **JWT Impersonation**: Database validates identity, not client claims
- ✅ **Session Hijacking**: Auth hash validation prevents cache misuse
- ✅ **Brute Force**: Rate limiting with exponential backoff
- ✅ **Injection Attacks**: Username format validation
- ✅ **Information Disclosure**: Generic error messages, structured logging
- ✅ **Race Conditions**: Thread-safe cache and rate limiter
- ✅ **Resource Exhaustion**: TTL expiration, connection cleanup

**Defense in Depth:**
1. **Input validation** (format checking)
2. **Rate limiting** (abuse prevention) 
3. **Database validation** (credential verification)
4. **Session management** (secure caching)
5. **Error handling** (information security)

## Deployment hardening

Place the MCP server behind NGINX for TLS termination and rate limiting; the app listens on an internal HTTP port only.

## Dependency vulnerabilities

### orjson (Feature Store extra)

The optional Feature Store (`uv sync --extra fs` or Docker `ENABLE_FS_MODULE=true`) installs `orjson` through `tdfs4ds` and its dependencies. The versions in the lockfile are affected by multiple advisories, including [GHSA-gxwc-9pfr-x84p](https://github.com/advisories/GHSA-gxwc-9pfr-x84p) and [GHSA-x24x-6cph-g679](https://github.com/advisories/GHSA-x24x-6cph-g679), for which no upstream patch was listed as of 2026-12-22. Exposure depends on how installed dependencies process data; the dependency graph alone does not establish an exploitable path.

Keep the Feature Store disabled when it is not needed. If it is enabled, restrict access to trusted clients and networks, assess the deployment's exposure, and monitor the advisories for compatible fixes. The default installation does not require `orjson` in the locked dependency graph. Verify installed wheel and container dependencies separately, since independently resolved dependencies may differ. Do not dismiss the alerts until all affected environments are fixed and verified.

### ChromaDB (Feature Store extra only)

The optional Feature Store module (`uv sync --extra fs`, Docker `ENABLE_FS_MODULE=true`) pulls in `tdfs4ds`, which depends on `chromadb`. As of the current release, ChromaDB 1.5.9 is affected by [CVE-2026-45829](https://nvd.nist.gov/vuln/detail/CVE-2026-45829) (GHSA-f4j7-r4q5-qw2c): a pre-authentication remote code execution vulnerability in the ChromaDB server API when `trust_remote_code=true` is used on collection creation. No patched ChromaDB release is available yet ([chroma-core/chroma#6717](https://github.com/chroma-core/chroma/issues/6717)).

**Default installs are not affected.** The base package and default Docker image do not include ChromaDB.

**If you enable the Feature Store module:**

- Do not expose ChromaDB ports to untrusted networks.
- Keep the MCP server behind TLS termination and authentication (`AUTH_MODE=basic` or `oauth`).
- Monitor the ChromaDB advisory for a patched release and upgrade promptly when available.

#### Temporary exception for open ChromaDB alerts

**Owner:** repository owner. **Approved:** 2026-11-27. **Review and expiry:** 2026-12-04; review earlier when a patched, compatible upstream release or a new exposure is reported. Retaining the Feature Store is a temporary risk decision, not a claim that these controls have been deployed or eliminate every risk. The alerts must remain open until a fix is verified.

The root lockfile resolves ChromaDB 1.5.9 through `teradata-mcp-server[fs] → tdfs4ds → chromadb` (also through `langchain-chroma`). The following advisories report no fixed version as of 2026-11-27: [GHSA-36p7-vc44-83pf](https://github.com/advisories/GHSA-36p7-vc44-83pf) (affected 0.4.17–1.5.9), [GHSA-2wm9-hf6c-p5cr](https://github.com/advisories/GHSA-2wm9-hf6c-p5cr) (0.4.17–1.5.9), and [GHSA-xph7-9rjv-w5fr](https://github.com/advisories/GHSA-xph7-9rjv-w5fr) (0.5.0–1.5.9). Exposure depends on whether a deployment runs or connects to a vulnerable Chroma server and exposes its APIs or shares tenants; this repository's lockfile alone does not establish deployment exposure.

Until the exception expires, deployment operators should restrict Chroma endpoints to trusted clients and networks, reject untrusted collection changes and remote model loading, and avoid sharing a vulnerable Chroma server across mutually untrusted tenants. Chroma authentication and SimpleRBAC alone must not be relied on for tenant isolation. Protect the MCP endpoint with TLS and the deployment's supported authentication and access controls. An operator must verify these controls in each affected deployment; if they cannot, isolate the affected deployment and escalate to the owner. Keep the Feature Store enabled only where these controls and the residual risk are accepted by the operator. Review the advisories and compatible `tdfs4ds` dependency metadata weekly and promptly test an upstream fix; do not dismiss the alerts or treat an expired exception as renewed.

### MCP SDK and HTTP transport

HTTP and SSE deployments should run `mcp>=1.28.1` (enforced in `pyproject.toml`) to address session-authentication and WebSocket validation issues in the MCP Python SDK (GHSA-jpw9-pfvf-9f58, GHSA-hvrp-rf83-w775, GHSA-vj7q-gjh5-988w). Enable server-side authentication for any internet-facing deployment; see [Authentication](#authentication) above.
