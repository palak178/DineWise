"""The tools the agent nodes call, plus the record/replay layer underneath them.

`web_search` finds candidate pages, `web_fetch` reads them behind the `safety.injection`
domain allowlist and returns the text wrapped as untrusted, and `cassette` makes both
deterministic and offline for the eval suite. Nothing here persists to the knowledge base:
these tools produce *evidence for a single run*, which the verifier then grades, and a search
snippet is not first-party enough to be a KB row.
"""

from dinewise.tools.cassette import (
    CassetteError,
    CassetteMiss,
    CassetteMode,
    CassetteTransport,
    HttpCassette,
    RecordedInteraction,
    cassette_key,
    was_replayed,
)
from dinewise.tools.web_fetch import (
    AllowlistGuard,
    FetchOutcome,
    FetchRefused,
    Refusal,
    WebFetchTool,
    allowlist_from_search_results,
    web_fetch_tool_definition,
)
from dinewise.tools.web_search import (
    SearchBackend,
    SearchLimits,
    SearchResponse,
    SearchResult,
    WebSearchTool,
    web_search_tool_definition,
)

__all__ = [
    "AllowlistGuard",
    "CassetteError",
    "CassetteMiss",
    "CassetteMode",
    "CassetteTransport",
    "FetchOutcome",
    "FetchRefused",
    "HttpCassette",
    "RecordedInteraction",
    "Refusal",
    "SearchBackend",
    "SearchLimits",
    "SearchResponse",
    "SearchResult",
    "WebFetchTool",
    "WebSearchTool",
    "allowlist_from_search_results",
    "cassette_key",
    "was_replayed",
    "web_fetch_tool_definition",
    "web_search_tool_definition",
]
