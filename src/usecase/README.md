# Custom MCP components

There are 2 ways to add custom MCP components. For the full walkthrough with code samples, see [Extending with custom tools](../../README.md#extending-with-custom-tools) in the root README.

## OpenAPI

Currently, there is no official OpenAPI specification for the Cortex API, 
but it is rather simple to create an OpenAPI specification for a specific API endpoint, given the integration between the Cortex MCP server infrastructure based on FastMCP and OpenAPI (see https://gofastmcp.com/integrations/openapi#openapi-fastmcp for more details).

To get started, visit the [Cortex API documentation](https://docs-cortex.paloaltonetworks.com/r/Cortex-Cloud-Platform-APIs/Cortex-Cloud-Platform-APIs).
Then proceed with the following steps:
1. Create the `src/usecase/custom_components/openapi/` directory if it does not exist, and add a yaml file there with the name of the MCP component, e.g., `custom_cortex_component.yaml`.
2. Your custom OpenAPI component should be based on the Cortex API documentation structure for a specific endpoint. Use the builtin files under `src/usecase/builtin_components/openapi/` for reference.
3. After defining the OpenAPI specification, the component is ready to go. The MCP server will collect it automatically.
4. Test the new MCP component by running the MCP server.

## Python

You can use Python to add more elaborate MCP components that require custom logic. 
MCP components written in Python are defined in a Module. To add a module, follow these steps:
1. Create a new Python file in the `src/usecase/custom_components/` directory.
2. Define a class that inherits from the base module class (`BaseModule`) with the necessary methods. See builtin modules under `src/usecase/builtin_components/` for reference.

   `_add_tool` requires a side-effect class. Pass `side_effect=` with one of `read` (read-only lookup), `action` (starts a Cortex action), `write` (changes tenant state), or `secret` (returns secret or credential material). The class decides registration, the MCP annotations published to clients, and whether write confirmation is required; a missing class fails closed — the module is skipped with only a startup log line and the tool is not registered. Builtin tool names are pre-registered in `HANDWRITTEN_SIDE_EFFECTS`, so builtin modules can omit `side_effect=`, but a custom tool must pass it.

3. The MCP server will automatically collect the new MCP components.
4. Test the new MCP component by adding a test under `tests/` (see the existing `tests/test_*.py` files) or by running the MCP server.
