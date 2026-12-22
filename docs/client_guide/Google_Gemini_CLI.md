# Using with gemini-cli

> **📍 Navigation:** [Documentation Home](../README.md) | [Server Guide](../README.md#-server-guide) | [Getting started](../server_guide/GETTING_STARTED.md) | [Architecture](../server_guide/ARCHITECTURE.md) | [Installation](../server_guide/INSTALLATION.md) | [Configuration](../server_guide/CONFIGURATION.md) | [Security](../server_guide/SECURITY.md) | [Customization](../server_guide/CUSTOMIZING.md) | [Client Guide](CLIENT_GUIDE.md)

> **⚠️ Version Compatibility Notice:** This integration requires gemini-cli version 0.1.9. Use the following command to run the correct version:
> ```bash
> npx @google/gemini-cli@0.1.9
> ```

1.	Make sure you have Teradata database access. (the most convenient way: Go to https://clearscape.teradata.com create account and login, start the environment and click on Run Demo)
2. Start the server using the [Docker installation steps](../server_guide/INSTALLATION.md#-method-2-docker-build-from-source). Use the username, password, and host from the previous step.
3.	Go to https://github.com/google-gemini/gemini-cli follow instruction to install
    * For authenticate, please use personal google email.
4.	Go to your project folder, create ```.gemini/settings.json``` accordingly
```
{
    "theme": "Default",
    "selectedAuthType" : "oauth-personal",

    "mcpServers": {
        "teradata-http": {
            "httpUrl" : "http://127.0.0.1:8001/mcp/",
            "timeout" : 300000
        }
    }
}
```
    * **Note:** The timeout is set to 300000ms (5 minutes) to accommodate long-running analytical operations like clustering. Adjust if needed.
5. Open a cmd terminal, type ```npx @google/gemini-cli@0.1.9``` and hit enter, now you should see gemini-cli interface.
    * **Note:** Using version 0.1.9 is required for compatibility with the Teradata MCP server.
