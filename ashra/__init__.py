"""Server-side assistant for the knowledge galaxy.

The package is intentionally kept separate from the viewer and from any one
model provider.  That keeps the notes, retrieval, conversation memory, tool
registry, orchestrator, connectors, and model transport independently
replaceable.

Exports are loaded on first use (PEP 562) so ``import ashra`` stays cheap and
``python -m ashra.<module>`` does not find the module already loaded.
"""

from importlib import import_module

__version__ = "0.9.0"

_LAZY_EXPORTS = {
    "SPAWN_TOOL_NAME": ".agents",
    "AgentRegistry": ".agents",
    "AgentResult": ".agents",
    "AgentSpec": ".agents",
    "SubagentRunner": ".agents",
    "build_default_agents": ".agents",
    "build_spawn_tool": ".agents",
    "ChatResult": ".chat",
    "ChatService": ".chat",
    "AppConfig": ".config",
    "load_config": ".config",
    "Capabilities": ".connectors",
    "Capability": ".connectors",
    "Connector": ".connectors",
    "ConnectorHealth": ".connectors",
    "ConnectorRegistry": ".connectors",
    "IngestResult": ".connectors",
    "PollResult": ".connectors",
    "Record": ".connectors",
    "ReplayConnector": ".connectors",
    "Source": ".connectors",
    "CredentialVault": ".credentials",
    "MemoryVault": ".credentials",
    "get_vault": ".credentials",
    "Database": ".db",
    "SQLiteSessionStore": ".db",
    "BrainError": ".errors",
    "ConfigError": ".errors",
    "NotConfiguredError": ".errors",
    "ProviderError": ".errors",
    "IntegrationConfig": ".integrations",
    "IntegrationManager": ".integrations",
    "load_integrations": ".integrations",
    "OllamaProvider": ".ollama",
    "local_health": ".ollama",
    "Orchestrator": ".orchestrator",
    "OrchestratorResult": ".orchestrator",
    "LANE_CLOUD": ".router",
    "LANE_LOCAL": ".router",
    "LANE_REFUSAL": ".router",
    "LaneRouter": ".router",
    "Route": ".router",
    "Permission": ".tools",
    "ToolRegistry": ".tools",
    "build_default_registry": ".tools",
}

__all__ = [
    "AgentRegistry",
    "AgentResult",
    "AgentSpec",
    "AppConfig",
    "BrainError",
    "Capabilities",
    "Capability",
    "ChatResult",
    "ChatService",
    "ConfigError",
    "Connector",
    "ConnectorHealth",
    "ConnectorRegistry",
    "CredentialVault",
    "Database",
    "IngestResult",
    "IntegrationConfig",
    "IntegrationManager",
    "LANE_CLOUD",
    "LANE_LOCAL",
    "LANE_REFUSAL",
    "LaneRouter",
    "MemoryVault",
    "NotConfiguredError",
    "OllamaProvider",
    "Orchestrator",
    "OrchestratorResult",
    "Permission",
    "PollResult",
    "ProviderError",
    "Record",
    "ReplayConnector",
    "Route",
    "SPAWN_TOOL_NAME",
    "SQLiteSessionStore",
    "Source",
    "SubagentRunner",
    "ToolRegistry",
    "build_default_agents",
    "build_default_registry",
    "build_spawn_tool",
    "get_vault",
    "load_config",
    "load_integrations",
    "local_health",
]


def __getattr__(name: str) -> object:
    """Import an export on first use and cache it on the module."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value
