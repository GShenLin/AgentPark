"""Harness CLI plugin management package."""
from .contracts import (
    CliPluginCapabilities,
    CliPluginCatalog,
    CliPluginItem,
    CliPluginManager,
    CliPluginOperationResult,
    PluginAction,
)
from .registry import list_harness_plugins, operate_harness_plugin, supports_plugins

__all__ = [
    "CliPluginCapabilities",
    "CliPluginCatalog",
    "CliPluginItem",
    "CliPluginManager",
    "CliPluginOperationResult",
    "PluginAction",
    "list_harness_plugins",
    "operate_harness_plugin",
    "supports_plugins",
]
