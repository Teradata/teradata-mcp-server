# Flowise Example with Teradata MCP

[![Teradata Agents](https://img.shields.io/badge/Teradata--Agents-Setup-green?style=for-the-badge&logo=teradata)](./flowise_teradata_agents/README.md)

Use this example to locally test Flowise and the Teradata MCP server with recommended defaults. 
Refer to the [Flowise client guide](../../docs/client_guide/Flowise_with_teradata_mcp_Guide.md) for walkthrough and screenshots.

## Prerequisites

- Docker
- Teradata database connection details

## Quick start

1. Build the image from the repository root using the [Docker installation steps](../../docs/server_guide/INSTALLATION.md#-method-2-docker-build-from-source).
2. Start both containers on a shared Docker network:

   ```bash
   export DATABASE_URI="teradata://username:password@host:1025/database"
   docker network create td-ai-stack
   docker run -d --name teradata-mcp-server --network td-ai-stack \
     -e DATABASE_URI teradata-mcp-server:latest
   docker run -d --name flowise --network td-ai-stack \
     -p 127.0.0.1:3000:3000 -v flowise-data:/root/.flowise \
     flowiseai/flowise:latest
   ```

3. Open Flowise at http://localhost:3000/.

4. Configure the agent
   1. Create an administrator account
   2. Click Agentflows>Add New
   3. Add an agent
      1. Select a LLM provider and model
      2. Select Tools>Custom MCP
      3. In *Custom MCP Parameters*, enter `{"url":"http://teradata-mcp-server:8001/mcp/"}`
      4. Click "Refresh" and you should be able to see and select the tools under *Available Actions*
      5. Build your flow, save and select the chat icon on top-right to test.

5. Remove the containers and their network:
   ```bash
   docker rm -f flowise teradata-mcp-server
   docker network rm td-ai-stack
   ```
