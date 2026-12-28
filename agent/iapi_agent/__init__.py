"""Python agent layer for intelligent-api.

The model (Anthropic Messages API or OpenAI Responses API) only ever calls
tools. Every tool goes through a permission check, strict argument
validation and the Go server, which keeps final authority over contracts and
data. Nothing is applied from inside a model turn: a change waits for an
owner's approval, and then the Go server's own apply (with its policy, stale
check and transaction) runs.
"""

__version__ = "0.1.0"
