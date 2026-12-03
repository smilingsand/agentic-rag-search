"""Minimal A5.2 Agent over existing read-only document tools."""
from .models import AgentRunResult, AgentSettings, load_agent_settings
from .runtime import DocumentAgent
from .dispatcher import ToolDispatcher

__all__ = ['DocumentAgent','ToolDispatcher','AgentSettings','AgentRunResult','load_agent_settings']
