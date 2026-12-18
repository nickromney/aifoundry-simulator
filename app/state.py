"""Shared per-application state: loaded config plus runtime stores."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from app.auth import JwksCache
from app.blocklists import Blocklists
from app.config import FoundryConfig
from app.content_safety import SafetyStats
from app.faults import FaultRules
from app.rate_limits import RateLimiter
from app.request_log import RequestLog
from app.response_store import ConversationStore, ResponseStore
from app.semantic_cache import SemanticCache


@dataclass
class AppState:
    config: FoundryConfig
    semantic_cache: SemanticCache = field(default_factory=SemanticCache)
    safety_stats: SafetyStats = field(default_factory=SafetyStats)
    responses: ResponseStore = field(default_factory=ResponseStore)
    conversations: ConversationStore = field(default_factory=ConversationStore)
    faults: FaultRules = field(default_factory=FaultRules)
    rate_limits: RateLimiter = field(default_factory=RateLimiter)
    requests: RequestLog = field(default_factory=RequestLog)
    jwks: JwksCache = field(default_factory=JwksCache)
    # The ids of the reasoning items most recently made, stored or not: app/responses.py takes them back.
    reasoning_made: deque[str] = field(default_factory=lambda: deque(maxlen=10_000))
    started_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        # The one writer of the loaded blocklists. It wraps the config's own
        # dict, so filter policies see every runtime edit immediately. Each
        # app instance loads its own config, so no copy is needed. An item
        # change flushes the semantic cache: cached answers were filtered under
        # the old items.
        self.blocklists = Blocklists(self.config, on_change=self.semantic_cache.flush)
