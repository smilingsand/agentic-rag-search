# Configuration

[中文](README_CN.md) | **English**

For a first run, use the [Quick Start](../Quick_Start_EN.md) to set up a local OpenSearch demo. The [Configuration Guide](../docs/Configuration_Guide_EN.md) covers precedence, parameter reference, and when settings take effect.

## Default Knowledge Bases

Default Type B and C publication and query workflows need the address and cluster UUID of an isolated local OpenSearch instance. Keep and edit the local `.env` in the correct project. The default workflow discovers published KBs. See [KB catalog and query targets](../docs/Configuration_Guide_EN.md#catalog) to add an authorized KB.

## Model and diagnostics

To enable Agentic Ask, copy the [model template](llm.config.example.toml) to `llm.config.toml` if that file does not already exist. Set the endpoint using the [model configuration instructions](../docs/Configuration_Guide_EN.md#model-config). Supply the API key only through `LLM_API_KEY` in the local `.env` or process environment. Set the research budget in [agent.yaml](agent.yaml). For troubleshooting, start with [platform diagnostic metadata](../docs/KB_TOOL_DIAGNOSTIC_EN.md#debug).

## Administrator configuration

Use the [explicit query configuration example](query.example.json) to check administrator-supplied query configuration.

## Which files to edit first

Start with the [environment template](../.env.example). If you only need Basic Query, you can skip the model and other optional settings.
