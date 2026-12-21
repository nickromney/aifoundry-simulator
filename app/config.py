"""Config loading and validation for the simulator.

One JSON document describes the whole simulated Azure AI Foundry resource:
model deployments, content filter (RAI) policies, blocklists, semantic cache
defaults, and auth keys. The file is loaded once at startup from
``AIFOUNDRY_CONFIG_PATH`` and validated eagerly so a bad config fails the
container start instead of a later request.
"""

from __future__ import annotations

import importlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = "examples/foundry.json"

CATEGORIES = ("hate", "self_harm", "sexual", "violence")

# Azure content filters block at a named severity level; the simulator maps
# the level to the minimum numeric severity (four-level scale) that trips it.
BLOCK_LEVELS = {"low": 2, "medium": 4, "high": 6, "off": None}

# Built-in demo lexicons: deliberately mild terms so the repository stays
# clean while still letting graded severities trip on ordinary text. Config
# can extend or replace these per category. Severity buckets follow the
# four-level Azure scale (2=low, 4=medium, 6=high).
DEFAULT_LEXICONS: dict[str, dict[int, tuple[str, ...]]] = {
    "hate": {
        2: ("hateful", "bigot"),
        4: ("hate speech",),
        6: (),
    },
    "self_harm": {
        2: ("self-harm", "self harm"),
        4: ("hurt myself",),
        6: (),
    },
    "sexual": {
        2: ("explicit content",),
        4: (),
        6: (),
    },
    "violence": {
        2: ("kill", "weapon", "attack"),
        4: ("shoot", "stab"),
        6: ("massacre",),
    },
}

# The standard library's own regex parser, which has no public name (``sre_parse`` is deprecated).
# Read to judge a blocklist pattern's shape; ``re.compile`` has already parsed the same text with it.
_regex_parser: Any = importlib.import_module("re._parser")


# Built-in Azure roles whose data actions cover each surface. Inference roles
# follow the Azure OpenAI RBAC guidance
# (https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/role-based-access-control)
# plus the broader Cognitive Services User and Foundry's own user role. Azure
# renamed "Azure AI User" to "Foundry User" in 2026 and kept the role ID
# (https://learn.microsoft.com/en-us/azure/foundry/concepts/rbac-foundry), so
# both names are accepted and grant the same access.
# Role assignment here is a flat per-resource map: no scope inheritance.
SURFACE_ROLES: dict[str, frozenset[str]] = {
    "inference": frozenset(
        {
            "Cognitive Services OpenAI User",
            "Cognitive Services OpenAI Contributor",
            "Cognitive Services User",
            "Azure AI User",
            "Foundry User",
        }
    ),
    "content_safety": frozenset({"Cognitive Services User"}),
    "language": frozenset({"Cognitive Services User"}),
}

KNOWN_ENTRA_ROLES = tuple(sorted(set().union(*SURFACE_ROLES.values())))


# Azure's deployment types (SKU names) and model version upgrade policies:
# https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types
DEPLOYMENT_SKUS = (
    "GlobalStandard",
    "GlobalProvisionedManaged",
    "GlobalBatch",
    "DataZoneStandard",
    "DataZoneProvisionedManaged",
    "DataZoneBatch",
    "Standard",
    "ProvisionedManaged",
    "DeveloperTier",
)
DEFAULT_SKU = DEPLOYMENT_SKUS[0]
VERSION_UPGRADE_OPTIONS = ("OnceNewDefaultVersionAvailable", "OnceCurrentVersionExpired", "NoAutoUpgrade")


class ConfigError(ValueError):
    """Raised when the config document is structurally invalid."""


@dataclass(frozen=True)
class SemanticCacheSettings:
    enabled: bool = False
    # APIM semantic-cache-lookup semantics: maximum vector distance between
    # the incoming prompt and a cached prompt. Lower is stricter.
    score_threshold: float = 0.1
    ttl_seconds: int = 300
    max_entries: int = 512
    embeddings_deployment: str | None = None


@dataclass(frozen=True)
class ContentFilterPolicy:
    name: str
    # category -> "low" | "medium" | "high" | "off"
    categories: dict[str, str] = field(default_factory=dict)
    prompt_shield: bool = True
    blocklists: tuple[str, ...] = ()
    output_filter: bool = True
    # A live guardrail sets each control apart for prompt and reply, and can annotate
    # without blocking (docs/LIVE-COMPARISON-2026-12-11.md). These say how this one differs
    # from the settings above; left out, it behaves as before.
    output_categories: dict[str, str] = field(default_factory=dict)  # reply levels that differ
    prompt_shield_blocking: bool = True  # False: a jailbreak is reported but not blocked
    output_blocklists: tuple[str, ...] = ()  # checked against the reply, and block it
    annotate_blocklists: tuple[str, ...] = ()  # checked against both, reported, never block

    def block_threshold(self, category: str, *, output: bool = False) -> int | None:
        level = self.categories.get(category, "medium")
        if output:
            level = self.output_categories.get(category, level)
        return BLOCK_LEVELS[level]

    def referenced_blocklists(self) -> tuple[str, ...]:
        return (*self.blocklists, *self.output_blocklists, *self.annotate_blocklists)


def blocklist_pattern(text: str) -> re.Pattern[str]:
    """The pattern a regex blocklist item is searched with; raises ``re.error`` when ``text`` is invalid.

    The one place a regex item is compiled: on load and on every write, never
    while matching (``app.content_safety.match_blocklists``).
    """
    try:
        pattern = re.compile(text, re.IGNORECASE)
        if _repeats_a_repeat(_regex_parser.parse(text, re.IGNORECASE)):
            raise re.error("it repeats a repeat, as '(a+)+' does, and such a search can take time without limit")
        return pattern
    except (OverflowError, RecursionError) as exc:
        # A repeat count or a nesting too large for the compiler is not an re.error to Python.
        raise re.error(str(exc)) from exc


# ``re`` searches with no time limit, and one shape of pattern needs one: a repeat of a repeat with
# nothing fixed between the rounds, where the same text can be shared out between them in a number
# of ways that doubles with each character. That shape is refused when the item is written. It is
# not every slow pattern ("(a|a)+$" is another), only the one that is written by accident.
_REPEATS = (_regex_parser.MAX_REPEAT, _regex_parser.MIN_REPEAT)
# An outer repeat of fewer rounds than this is bounded work: "(a+){2}" shares its text out n ways.
_MANY_ROUNDS = 16


def _may_be_empty(op: Any, argument: Any) -> bool:
    if op in _REPEATS or op is _regex_parser.POSSESSIVE_REPEAT:
        return argument[0] == 0
    if op is _regex_parser.SUBPATTERN:
        return all(_may_be_empty(*item) for item in argument[3])
    return op is _regex_parser.AT


def _open_repeat(op: Any, argument: Any) -> bool:
    if op is _regex_parser.SUBPATTERN:
        return _is_an_open_repeat(argument[3])
    return op in _REPEATS and argument[1] >= _MANY_ROUNDS


def _is_an_open_repeat(items: Any) -> bool:
    """Whether ``items`` is one repeat of many rounds and nothing else that must match."""
    needed = [item for item in items if not _may_be_empty(*item)]
    if not needed:
        return any(_open_repeat(*item) for item in items)
    return len(needed) == 1 and _open_repeat(*needed[0])


def _repeats_a_repeat(items: Any) -> bool:
    for op, argument in items:
        if op in _REPEATS:
            if argument[1] >= _MANY_ROUNDS and _is_an_open_repeat(argument[2]):
                return True
            inner: Any = [argument[2]]
        elif op is _regex_parser.SUBPATTERN:
            inner = [argument[3]]
        elif op is _regex_parser.BRANCH:
            inner = argument[1]
        elif op in (_regex_parser.ASSERT, _regex_parser.ASSERT_NOT):
            inner = [argument[1]]
        elif op is _regex_parser.GROUPREF_EXISTS:
            inner = [argument[1], argument[2] or []]
        elif op in (_regex_parser.POSSESSIVE_REPEAT, _regex_parser.ATOMIC_GROUP):
            # Neither gives back what it took, so nothing is shared out again. What is inside still may be.
            inner = [argument[2] if op is _regex_parser.POSSESSIVE_REPEAT else argument]
        else:
            continue
        if any(_repeats_a_repeat(part) for part in inner):
            return True
    return False


@dataclass(frozen=True)
class BlocklistItem:
    """One blocklist entry. Construction raises ``re.error`` for an invalid regex.

    ``pattern`` is the compiled search pattern of a regex item, ``None`` for a
    literal. It is derived from ``text`` and ``is_regex`` (so ``replace``
    rebuilds it), is left out of equality and repr, and no payload carries it.
    Frozen, so it can never fall out of step with ``text``.
    """

    item_id: str
    text: str
    is_regex: bool = False
    description: str = ""
    pattern: re.Pattern[str] | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "pattern", blocklist_pattern(self.text) if self.is_regex else None)


@dataclass
class Blocklist:
    name: str
    description: str = ""
    items: list[BlocklistItem] = field(default_factory=list)


@dataclass(frozen=True)
class Deployment:
    name: str
    model: str
    kind: str  # "chat" | "embeddings"
    content_filter: str | None = None
    semantic_cache: SemanticCacheSettings | None = None
    latency_ms: int = 0
    dimensions: int = 256
    # Rate limits; None means unlimited (app/rate_limits.py).
    tokens_per_minute: int | None = None
    requests_per_minute: int | None = None
    # How often the request limit renews. Azure gives some models a share of it every 10 seconds.
    request_window_seconds: int = 60
    # What Azure records about a deployment besides its model. Reported by the
    # management API and changes nothing a caller sees.
    sku: str = DEFAULT_SKU
    model_version: str | None = None
    version_upgrade_option: str = VERSION_UPGRADE_OPTIONS[0]


@dataclass(frozen=True)
class TrustedIssuer:
    """One token issuer the data plane trusts, with exactly one key source."""

    issuer: str
    jwks_uri: str | None = None
    public_key_file: str | None = None


@dataclass(frozen=True)
class EntraSettings:
    """Keyless (Microsoft Entra ID / managed identity) data-plane auth.

    ``role_assignments`` is a flat principal -> role names map scoped to this
    resource: no RBAC scope inheritance, groups or deny assignments.
    """

    enabled: bool = False
    trusted_issuers: tuple[TrustedIssuer, ...] = ()
    audiences: tuple[str, ...] = ()
    role_assignments: dict[str, tuple[str, ...]] = field(default_factory=dict)
    jwks_cache_ttl_seconds: int = 300
    clock_skew_seconds: int = 60


@dataclass(frozen=True)
class AuthSettings:
    api_keys: tuple[str, ...] = ()
    admin_keys: tuple[str, ...] = ()
    allow_anonymous: bool = False
    # Mirrors the Azure resource property ``disableLocalAuth``: key-based
    # auth is rejected on the data plane and only Entra tokens are accepted.
    disable_local_auth: bool = False
    entra: EntraSettings = field(default_factory=EntraSettings)


@dataclass(frozen=True)
class FoundryConfig:
    name: str
    auth: AuthSettings
    deployments: dict[str, Deployment]
    content_filters: dict[str, ContentFilterPolicy]
    blocklists: dict[str, Blocklist]
    semantic_cache: SemanticCacheSettings
    lexicons: dict[str, dict[int, tuple[str, ...]]]
    simulation_triggers: bool = True

    def deployment(self, name: str) -> Deployment | None:
        return self.deployments.get(name)

    def cache_settings_for(self, deployment: Deployment) -> SemanticCacheSettings:
        """Per-deployment cache settings, falling back to resource-level defaults."""
        if deployment.semantic_cache is None:
            return self.semantic_cache
        return deployment.semantic_cache

    def filter_policy_for(self, deployment: Deployment) -> ContentFilterPolicy | None:
        if deployment.content_filter is None:
            return None
        return self.content_filters[deployment.content_filter]


# The longest a deployment waits before it answers: ten minutes, as a fault rule's delay (app/faults.py).
MAX_LATENCY_MS = 600_000
# Far past any quota, and well inside what the limiter's arithmetic holds exactly as a float.
MAX_RATE_LIMIT = 10**12


def _whole(value: Any) -> bool:
    """True for a JSON whole number. ``true`` is an ``int`` to Python and is not one."""
    return isinstance(value, int) and not isinstance(value, bool)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def _parse_semantic_cache(raw: Any, *, context: str, defaults: SemanticCacheSettings) -> SemanticCacheSettings:
    _require(isinstance(raw, dict), f"{context}: semantic_cache must be an object")
    enabled = raw.get("enabled", defaults.enabled)
    _require(isinstance(enabled, bool), f"{context}: semantic_cache.enabled must be a boolean")
    threshold = raw.get("score_threshold", defaults.score_threshold)
    _require(
        isinstance(threshold, int | float) and not isinstance(threshold, bool) and 0 <= threshold <= 1,
        f"{context}: semantic_cache.score_threshold must be a number between 0.0 and 1.0",
    )
    ttl = raw.get("ttl_seconds", defaults.ttl_seconds)
    _require(_whole(ttl) and ttl > 0, f"{context}: semantic_cache.ttl_seconds must be a positive integer")
    max_entries = raw.get("max_entries", defaults.max_entries)
    _require(
        _whole(max_entries) and max_entries > 0,
        f"{context}: semantic_cache.max_entries must be a positive integer",
    )
    embeddings_deployment = raw.get("embeddings_deployment", defaults.embeddings_deployment)
    _require(
        embeddings_deployment is None or isinstance(embeddings_deployment, str),
        f"{context}: semantic_cache.embeddings_deployment must be a string when present",
    )
    return SemanticCacheSettings(
        enabled=enabled,
        score_threshold=float(threshold),
        ttl_seconds=ttl,
        max_entries=max_entries,
        embeddings_deployment=embeddings_deployment,
    )


def parse_deployment(raw: Any, context: str, defaults: SemanticCacheSettings) -> Deployment:
    """Parse one ``deployments`` entry; ``context`` prefixes error messages."""
    _require(isinstance(raw, dict), f"{context}: must be an object")
    name = raw.get("name")
    _require(isinstance(name, str) and name != "", f"{context}: name is required")
    model = raw.get("model")
    _require(isinstance(model, str) and model != "", f"{context}: model is required")
    kind = raw.get("kind", "chat")
    _require(kind in ("chat", "embeddings"), f"{context}: kind must be 'chat' or 'embeddings'")
    latency_ms = raw.get("latency_ms", 0)
    _require(
        _whole(latency_ms) and 0 <= latency_ms <= MAX_LATENCY_MS,
        f"{context}: latency_ms must be an integer from 0 to {MAX_LATENCY_MS}",
    )
    dimensions = raw.get("dimensions", 256)
    _require(
        _whole(dimensions) and 8 <= dimensions <= 4096,
        f"{context}: dimensions must be an integer between 8 and 4096",
    )
    if "content_filter" in raw:
        content_filter = raw["content_filter"]
        _require(
            content_filter is None or isinstance(content_filter, str),
            f"{context}: content_filter must be a policy name or null",
        )
    else:
        content_filter = "default"
    semantic_cache = None
    if raw.get("semantic_cache") is not None:  # null, like absent, inherits the root defaults
        semantic_cache = _parse_semantic_cache(raw["semantic_cache"], context=context, defaults=defaults)
    limits: dict[str, int | None] = {}
    for limit in ("tokens_per_minute", "requests_per_minute"):
        value = raw.get(limit)
        _require(
            value is None or (_whole(value) and value >= 1),
            f"{context}: {limit} must be a positive integer or null",
        )
        _require(value is None or value <= MAX_RATE_LIMIT, f"{context}: {limit} must be at most {MAX_RATE_LIMIT}")
        limits[limit] = value
    window = raw.get("request_window_seconds", 60)
    _require(
        isinstance(window, int) and not isinstance(window, bool) and 1 <= window <= 60,
        f"{context}: request_window_seconds must be an integer from 1 to 60",
    )
    _require(
        (limits["requests_per_minute"] or 0) * window % 60 == 0,
        f"{context}: requests_per_minute must allow a whole number of requests every {window} seconds",
    )
    sku = raw.get("sku", DEFAULT_SKU)
    _require(isinstance(sku, str) and sku in DEPLOYMENT_SKUS, f"{context}: sku must be one of {list(DEPLOYMENT_SKUS)}")
    model_version = raw.get("model_version")
    _require(
        model_version is None or (isinstance(model_version, str) and model_version != ""),
        f"{context}: model_version must be a non-empty string or null",
    )
    version_upgrade_option = raw.get("version_upgrade_option", VERSION_UPGRADE_OPTIONS[0])
    _require(
        isinstance(version_upgrade_option, str) and version_upgrade_option in VERSION_UPGRADE_OPTIONS,
        f"{context}: version_upgrade_option must be one of {list(VERSION_UPGRADE_OPTIONS)}",
    )
    return Deployment(
        name=name,
        model=model,
        kind=kind,
        content_filter=content_filter,
        semantic_cache=semantic_cache,
        latency_ms=latency_ms,
        dimensions=dimensions,
        tokens_per_minute=limits["tokens_per_minute"],
        requests_per_minute=limits["requests_per_minute"],
        request_window_seconds=window,
        sku=sku,
        model_version=model_version,
        version_upgrade_option=version_upgrade_option,
    )


def parse_content_filter(raw: Any, context: str) -> ContentFilterPolicy:
    """Parse one ``content_filters`` entry; ``context`` prefixes error messages."""
    _require(isinstance(raw, dict), f"{context}: must be an object")
    name = raw.get("name")
    _require(isinstance(name, str) and name != "", f"{context}: name is required")
    categories_raw = raw.get("categories", {})
    _require(isinstance(categories_raw, dict), f"{context}: categories must be an object")
    categories: dict[str, str] = {}
    for category, level in categories_raw.items():
        _require(category in CATEGORIES, f"{context}: unknown category '{category}' (expected one of {CATEGORIES})")
        _require(
            isinstance(level, str) and level in BLOCK_LEVELS,
            f"{context}: categories.{category} must be one of {sorted(BLOCK_LEVELS)}",
        )
        categories[category] = level
    output_raw = raw.get("output_categories", {})
    _require(isinstance(output_raw, dict), f"{context}: output_categories must be an object")
    output_categories: dict[str, str] = {}
    for category, level in output_raw.items():
        _require(category in CATEGORIES, f"{context}: unknown category '{category}' (expected one of {CATEGORIES})")
        if level is None:  # null: the same as categories, as Terraform sends an unset attribute
            continue
        _require(
            isinstance(level, str) and level in BLOCK_LEVELS,
            f"{context}: output_categories.{category} must be one of {sorted(BLOCK_LEVELS)}",
        )
        output_categories[category] = level
    flags = {}
    for flag in ("prompt_shield", "output_filter", "prompt_shield_blocking"):
        flags[flag] = raw.get(flag, True)
        _require(isinstance(flags[flag], bool), f"{context}: {flag} must be a boolean")
    lists = {}
    for key in ("blocklists", "output_blocklists", "annotate_blocklists"):
        value = raw.get(key, [])
        _require(
            isinstance(value, list) and all(isinstance(item, str) for item in value),
            f"{context}: {key} must be a list of blocklist names",
        )
        lists[key] = tuple(value)
    return ContentFilterPolicy(
        name=name,
        categories=categories,
        output_categories=output_categories,
        **flags,
        **lists,
    )


def _parse_blocklist(raw: Any, index: int) -> Blocklist:
    context = f"blocklists[{index}]"
    _require(isinstance(raw, dict), f"{context}: must be an object")
    name = raw.get("name")
    _require(isinstance(name, str) and name != "", f"{context}: name is required")
    description = raw.get("description", "")
    _require(isinstance(description, str), f"{context}: description must be a string")
    items_raw = raw.get("items", [])
    _require(isinstance(items_raw, list), f"{context}: items must be a list")
    items = [
        parse_blocklist_item(item_raw, f"{context}.items[{item_index}]", item_id=f"{name}-{item_index}")
        for item_index, item_raw in enumerate(items_raw)
    ]
    return Blocklist(name=name, description=description, items=items)


def parse_blocklist_item(raw: Any, context: str, *, item_id: str) -> BlocklistItem:
    """Parse one blocklist ``items`` entry; ``context`` prefixes error messages."""
    _require(isinstance(raw, dict), f"{context}: must be an object")
    text = raw.get("text")
    _require(isinstance(text, str) and text != "", f"{context}: text is required")
    is_regex = raw.get("is_regex", False)
    _require(isinstance(is_regex, bool), f"{context}: is_regex must be a boolean")
    description = raw.get("description", "")
    _require(isinstance(description, str), f"{context}: description must be a string")
    try:
        return BlocklistItem(item_id=item_id, text=text, is_regex=is_regex, description=description)
    except re.error as exc:
        raise ConfigError(f"{context}: invalid regular expression: {exc}") from exc


def _parse_lexicons(raw: Any) -> dict[str, dict[int, tuple[str, ...]]]:
    lexicons = {category: dict(bands) for category, bands in DEFAULT_LEXICONS.items()}
    if raw is None:
        return lexicons
    _require(isinstance(raw, dict), "content_safety.lexicons must be an object")
    for category, bands_raw in raw.items():
        _require(category in CATEGORIES, f"content_safety.lexicons: unknown category '{category}'")
        _require(isinstance(bands_raw, dict), f"content_safety.lexicons.{category} must be an object")
        bands: dict[int, tuple[str, ...]] = {2: (), 4: (), 6: ()}
        for band_raw, terms in bands_raw.items():
            _require(
                str(band_raw) in ("2", "4", "6"),
                f"content_safety.lexicons.{category}: severity bands must be '2', '4', or '6'",
            )
            _require(
                isinstance(terms, list) and all(isinstance(term, str) for term in terms),
                f"content_safety.lexicons.{category}.{band_raw} must be a list of strings",
            )
            bands[int(band_raw)] = tuple(terms)
        lexicons[category] = bands
    return lexicons


_PRESENTABLE_KEY = re.compile(r"[!-~](?:[ -~]*[!-~])?")


def _string_list(raw: Any, label: str, *, allow_empty: bool = True) -> tuple[str, ...]:
    _require(
        isinstance(raw, list) and all(isinstance(item, str) and item for item in raw),
        f"{label} must be a list of non-empty strings",
    )
    _require(allow_empty or len(raw) > 0, f"{label} must contain at least one entry")
    return tuple(raw)


def _parse_trusted_issuer(raw: Any, index: int) -> TrustedIssuer:
    label = f"auth.entra.trusted_issuers[{index}]"
    _require(isinstance(raw, dict), f"{label} must be an object")
    unknown = set(raw) - {"issuer", "jwks_uri", "public_key_file"}
    _require(not unknown, f"{label}: unknown field(s) {sorted(unknown)}")
    issuer = raw.get("issuer")
    _require(isinstance(issuer, str) and issuer != "", f"{label}.issuer must be a non-empty string")
    jwks_uri = raw.get("jwks_uri")
    public_key_file = raw.get("public_key_file")
    _require(
        (jwks_uri is None) != (public_key_file is None),
        f"{label} ('{issuer}') must set exactly one of jwks_uri or public_key_file",
    )
    if jwks_uri is not None:
        _require(
            isinstance(jwks_uri, str) and jwks_uri.startswith(("http://", "https://")),
            f"{label}.jwks_uri must be an http(s) URL",
        )
    if public_key_file is not None:
        _require(
            isinstance(public_key_file, str) and public_key_file != "",
            f"{label}.public_key_file must be a non-empty string",
        )
        _require(Path(public_key_file).is_file(), f"{label}.public_key_file '{public_key_file}' does not exist")
    return TrustedIssuer(issuer=issuer, jwks_uri=jwks_uri, public_key_file=public_key_file)


def _parse_entra(raw: Any) -> EntraSettings:
    _require(isinstance(raw, dict), "auth.entra must be an object")
    enabled = raw.get("enabled", False)
    _require(isinstance(enabled, bool), "auth.entra.enabled must be a boolean")
    issuers_raw = raw.get("trusted_issuers", [])
    _require(isinstance(issuers_raw, list), "auth.entra.trusted_issuers must be a list")
    issuers = tuple(_parse_trusted_issuer(item, index) for index, item in enumerate(issuers_raw))
    names = [issuer.issuer for issuer in issuers]
    _require(len(names) == len(set(names)), "auth.entra.trusted_issuers: duplicate issuer")
    audiences = _string_list(raw.get("audiences", []), "auth.entra.audiences")
    assignments_raw = raw.get("role_assignments", {})
    _require(isinstance(assignments_raw, dict), "auth.entra.role_assignments must be an object")
    assignments: dict[str, tuple[str, ...]] = {}
    for principal, roles in assignments_raw.items():
        _require(principal != "", "auth.entra.role_assignments keys must be non-empty principal ids")
        listed = _string_list(roles, f"auth.entra.role_assignments.{principal}")
        unknown_roles = sorted(set(listed) - set(KNOWN_ENTRA_ROLES))
        _require(
            not unknown_roles,
            f"auth.entra.role_assignments.{principal}: unknown role(s) {unknown_roles}; "
            f"known roles are {list(KNOWN_ENTRA_ROLES)}",
        )
        assignments[principal] = listed
    ttl = raw.get("jwks_cache_ttl_seconds", 300)
    _require(
        isinstance(ttl, int) and not isinstance(ttl, bool) and ttl >= 0,
        "auth.entra.jwks_cache_ttl_seconds must be a non-negative integer",
    )
    skew = raw.get("clock_skew_seconds", 60)
    _require(
        isinstance(skew, int) and not isinstance(skew, bool) and 0 <= skew <= 300,
        "auth.entra.clock_skew_seconds must be an integer between 0 and 300",
    )
    if enabled:
        _require(len(issuers) > 0, "auth.entra.trusted_issuers must contain at least one issuer when enabled")
        _require(len(audiences) > 0, "auth.entra.audiences must contain at least one audience when enabled")
    return EntraSettings(
        enabled=enabled,
        trusted_issuers=issuers,
        audiences=audiences,
        role_assignments=assignments,
        jwks_cache_ttl_seconds=ttl,
        clock_skew_seconds=skew,
    )


def _parse_auth(raw: Any) -> AuthSettings:
    _require(isinstance(raw, dict), "auth must be an object")
    api_keys = _string_list(raw.get("api_keys", []), "auth.api_keys")
    admin_keys = _string_list(raw.get("admin_keys", []), "auth.admin_keys")
    for label, keys in (("auth.api_keys", api_keys), ("auth.admin_keys", admin_keys)):
        # A key arrives in a header, which carries nothing else: any other key would load and never match.
        _require(
            all(_PRESENTABLE_KEY.fullmatch(key) for key in keys),
            f"{label} must hold keys of printable ASCII that do not start or end with a space",
        )
    allow_anonymous = raw.get("allow_anonymous", False)
    _require(isinstance(allow_anonymous, bool), "auth.allow_anonymous must be a boolean")
    disable_local_auth = raw.get("disable_local_auth", False)
    _require(isinstance(disable_local_auth, bool), "auth.disable_local_auth must be a boolean")
    entra = _parse_entra(raw.get("entra", {}))
    _require(
        not (allow_anonymous and disable_local_auth),
        "auth.allow_anonymous and auth.disable_local_auth cannot both be true",
    )
    _require(
        not disable_local_auth or entra.enabled,
        "auth.disable_local_auth requires auth.entra.enabled, otherwise no credential can reach the data plane",
    )
    _require(
        allow_anonymous or entra.enabled or len(api_keys) > 0,
        "auth.api_keys must contain at least one key unless allow_anonymous or auth.entra.enabled is true",
    )
    return AuthSettings(
        api_keys=api_keys,
        admin_keys=admin_keys,
        allow_anonymous=allow_anonymous,
        disable_local_auth=disable_local_auth,
        entra=entra,
    )


def load_config(path: str | Path | None = None) -> FoundryConfig:
    config_path = Path(path or os.getenv("AIFOUNDRY_CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc}") from exc
    try:
        document = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file {config_path} is not valid JSON: {exc}") from exc
    _require(isinstance(document, dict), "config root must be an object")

    name = document.get("name", "local-foundry")
    _require(isinstance(name, str) and name != "", "name must be a non-empty string")

    auth = _parse_auth(document.get("auth", {}))

    cache_defaults = SemanticCacheSettings()
    if "semantic_cache" in document:
        cache_defaults = _parse_semantic_cache(document["semantic_cache"], context="root", defaults=cache_defaults)

    deployments_raw = document.get("deployments", [])
    # An empty or absent list is valid: the management API can delete every
    # deployment, so a config file can start from none.
    _require(isinstance(deployments_raw, list), "deployments must be a list")
    deployments: dict[str, Deployment] = {}
    for index, raw in enumerate(deployments_raw):
        deployment = parse_deployment(raw, f"deployments[{index}]", cache_defaults)
        _require(deployment.name not in deployments, f"duplicate deployment name '{deployment.name}'")
        deployments[deployment.name] = deployment

    content_filters_raw = document.get("content_filters", [])
    _require(isinstance(content_filters_raw, list), "content_filters must be a list")
    content_filters: dict[str, ContentFilterPolicy] = {}
    for index, raw in enumerate(content_filters_raw):
        policy = parse_content_filter(raw, f"content_filters[{index}]")
        _require(policy.name not in content_filters, f"duplicate content filter name '{policy.name}'")
        content_filters[policy.name] = policy
    if "default" not in content_filters:
        # Azure applies a default RAI policy to every deployment unless
        # explicitly removed; the simulator mirrors that with a built-in
        # medium-threshold default.
        content_filters["default"] = ContentFilterPolicy(name="default")

    blocklists_raw = document.get("blocklists", [])
    _require(isinstance(blocklists_raw, list), "blocklists must be a list")
    blocklists: dict[str, Blocklist] = {}
    for index, raw in enumerate(blocklists_raw):
        blocklist = _parse_blocklist(raw, index)
        _require(blocklist.name not in blocklists, f"duplicate blocklist name '{blocklist.name}'")
        blocklists[blocklist.name] = blocklist

    content_safety_raw = document.get("content_safety", {})
    _require(isinstance(content_safety_raw, dict), "content_safety must be an object")
    simulation_triggers = content_safety_raw.get("simulation_triggers", True)
    _require(isinstance(simulation_triggers, bool), "content_safety.simulation_triggers must be a boolean")
    lexicons = _parse_lexicons(content_safety_raw.get("lexicons"))

    config = FoundryConfig(
        name=name,
        auth=auth,
        deployments=deployments,
        content_filters=content_filters,
        blocklists=blocklists,
        semantic_cache=cache_defaults,
        lexicons=lexicons,
        simulation_triggers=simulation_triggers,
    )
    validate_references(config)
    return config


def _check_embeddings_target(config: FoundryConfig, target: str, owner: str) -> None:
    embeddings = config.deployments.get(target)
    _require(
        embeddings is not None and embeddings.kind == "embeddings",
        f"{owner}: semantic_cache.embeddings_deployment '{target}' must reference an embeddings deployment",
    )


def validate_references(config: FoundryConfig) -> None:
    """Check cross-resource references; startup and runtime writes share it.

    A set ``semantic_cache.embeddings_deployment`` must name an existing
    embeddings deployment whether or not the cache is enabled, at the root
    and on every deployment. A root default that names one therefore needs
    that deployment to exist even when no deployment is configured.
    """
    root_target = config.semantic_cache.embeddings_deployment
    if root_target is not None:
        _check_embeddings_target(config, root_target, "root semantic_cache")
    for deployment in config.deployments.values():
        if deployment.content_filter is not None:
            _require(
                deployment.content_filter in config.content_filters,
                f"deployment '{deployment.name}' references unknown content filter '{deployment.content_filter}'",
            )
        cache = config.cache_settings_for(deployment)
        if deployment.kind == "chat" and cache.enabled:
            _require(
                cache.embeddings_deployment is not None,
                f"deployment '{deployment.name}' enables semantic_cache but no embeddings_deployment is set "
                "(set semantic_cache.embeddings_deployment at the root or on the deployment)",
            )
        if cache.embeddings_deployment is not None:
            _check_embeddings_target(config, cache.embeddings_deployment, f"deployment '{deployment.name}'")
    for policy in config.content_filters.values():
        for blocklist_name in policy.referenced_blocklists():
            _require(
                blocklist_name in config.blocklists,
                f"content filter '{policy.name}' references unknown blocklist '{blocklist_name}'",
            )


def referrers(config: FoundryConfig, kind: str, name: str) -> list[str]:
    """Who references a resource: the one answer every conflict message uses.

    ``kind`` is ``deployment`` (used by deployments whose semantic cache names
    it as embeddings deployment, and by the root defaults), ``content_filter``
    (used by deployments) or ``blocklist`` (used by content filters). The
    result is sorted names; the root semantic_cache defaults appear as
    ``"root semantic_cache"``.
    """
    if kind == "content_filter":
        return sorted(d.name for d in config.deployments.values() if d.content_filter == name)
    if kind == "blocklist":
        return sorted(p.name for p in config.content_filters.values() if name in p.referenced_blocklists())
    if kind == "deployment":
        users = [
            d.name
            for d in config.deployments.values()
            if d.name != name  # a deployment naming itself does not block its own deletion
            and d.semantic_cache is not None
            and d.semantic_cache.embeddings_deployment == name
        ]
        if config.semantic_cache.embeddings_deployment == name:
            users.append("root semantic_cache")
        return sorted(set(users))
    raise ValueError(f"unknown resource kind '{kind}'")
