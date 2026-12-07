"""HW3 agent: tool calling, MCP ticket catalog, agentic RAG, memory and feedback."""

__all__ = ["Agent"]


def __getattr__(name: str):
    if name == "Agent":
        from src.hw3.agent import Agent

        return Agent
    raise AttributeError(name)
