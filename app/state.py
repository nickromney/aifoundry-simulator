"""Shared per-application state: loaded config plus runtime stores."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.auth import JwksCache
from app.blocklists import Blocklists
from app.config import FoundryConfig
from app.content_safety import SafetyStats
from app.response_store import ResponseStore
from app.semantic_cache import SemanticCache


@dataclass
class AppState:
    config: FoundryConfig
    semantic_cache: SemanticCache = field(default_factory=SemanticCache)
    safety_stats: SafetyStats = field(default_factory=SafetyStats)
    responses: ResponseStore = field(default_factory=ResponseStore)
    jwks: JwksCache = field(default_factory=JwksCache)
    started_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        # The one writer of the loaded blocklists. It wraps the config's own
        # dict, so filter policies see every runtime edit immediately. Each
        # app instance loads its own config, so no copy is needed.
        self.blocklists = Blocklists(self.config)
