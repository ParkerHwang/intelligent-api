"""LangChain adapter: the same four tools as LangChain StructuredTools.

For people who already run a LangChain agent. Each tool is bound to one
user; calling it goes through the same ToolExecutor (role check, strict
validation, then the Go server), so LangChain adds no way around the rules.
The JSON schema is passed as-is, so LangChain does not coerce arguments
before the executor sees them. Optional: `pip install 'iapi-agent[langchain]'`.
"""

from __future__ import annotations

from .approvals import Ledger
from .auth import User
from .goclient import GoClient
from .metrics import Metrics
from .tools import ToolExecutor, tools_for


def langchain_tools(go: GoClient, user: User, ledger: Ledger, metrics: Metrics | None = None) -> list:
    from langchain_core.tools import StructuredTool, ToolException

    metrics = metrics or Metrics()
    ex = ToolExecutor(go, user, ledger, metrics, "langchain")

    def make(name: str):
        def run(**kwargs) -> str:
            out = ex.run(name, kwargs)
            if not out.ok:
                raise ToolException(out.content)  # with handle_tool_error=True, LangChain returns it to the model
            return out.content
        return run

    return [StructuredTool.from_function(func=make(t.name), name=t.name, description=t.description,
                                         args_schema=t.schema, handle_tool_error=True)
            for t in tools_for(user.role)]
