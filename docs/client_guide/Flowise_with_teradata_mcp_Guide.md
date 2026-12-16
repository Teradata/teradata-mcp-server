# Teradata MCP server in Flowise

> **📍 Navigation:** [Documentation Home](../README.md) | [Server Guide](../README.md#-server-guide) | [Getting started](../server_guide/GETTING_STARTED.md) | [Architecture](../server_guide/ARCHITECTURE.md) | [Installation](../server_guide/INSTALLATION.md) | [Configuration](../server_guide/CONFIGURATION.md) | [Security](../server_guide/SECURITY.md) | [Customization](../server_guide/CUSTOMIZING.md) | [Client Guide](CLIENT_GUIDE.md)

1.	**Make sure you have Teradata database access.** (the most convenient way: Go to https://clearscape.teradata.com create account and login, start the environment and click on Run Demo)
2. **Start Flowise and the Teradata MCP server** using the [Flowise example](../../examples/app-flowise/README.md#quick-start).

3. **Login to Flowise** at http://127.0.0.1:3000

first time login - Complete organization setup (set any username and password)

![alt text](../media/flowise/flowise-org-setup.png)

4. **How to configure Teradata MCP server into Flowise Agentflow**

   - 4.1. Go Into Agentflows menu and Add new
   ![alt text](../media/flowise/Agentflow-add.png)
   - 4.2. Drag and Drop Agent and connect it with Start Node
   ![alt text](../media/flowise/Drag-Agent.png)
   ![alt text](../media/flowise/conntect-Agent-with-StartNode.png)
   - 4.3. Set up LLM credentials and LLM for Agent

        - Double click on Agent-0 , it will show Model to select model from various provider
        - select provider like Azure ChatOpenAI and set Azure ChatOpenAI Parameters, 
        - for connect Credentails select -Create New-, fill details and Add
        ![alt text](../media/flowise/Select-LLM-Provider.png)
        ![alt text](../media/flowise/Configure-LLM-Model.png)
        ![alt text](../media/flowise/configure-LLM-creds.png)
   - 4.4. Add Teradata MCP server as custom MCP server for Tools
       - Click on Add Tools
       - Select Custom MCP server
       - Setup - Custom MCP Server Parameters

        ```
        {
            "url": "http://teradata-mcp-server:8001/mcp/"
            
        }
        ```

       - Refresh Button of Available Actions
       - Click on Drop down to select tools for Agent
       ![alt text](../media/flowise/Select-custom-mcp.png)![alt text](../media/flowise/Configure-custom-mcp.png)
       ![alt text](../media/flowise/MCP-tools-Drop-down.png)![alt text](../media/flowise/Select-tools-from-mcp.png)

5.  **Save Agentflow with anyName**
![alt text](../media/flowise/Save-AgentFlow.png)

6. **Execute AgentFlow**
![alt text](../media/flowise/Execute-Agent-Flow.png)

![alt text](../media/flowise/tool-execution.png)