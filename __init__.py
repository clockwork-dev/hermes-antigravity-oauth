"""Hermes Agent model-provider plugin for Google Antigravity OAuth subscriptions."""

from __future__ import annotations

import logging
from typing import Any

from hermes_cli.auth_constants import AuthError
from providers import register_provider
from providers.base import ProviderProfile

if __package__:
    from .models import (
        _FALLBACK_FAMILIES,
        _FALLBACK_MODELS,
        _MODEL_CAPABILITIES,
        DEFAULT_MODEL,
        EFFORT_LEVELS,
        MODEL_ALIASES,
        MODEL_CAPABILITIES,
        get_annotated_models,
        get_available_models,
        get_model_catalog,
        invalidate_model_catalog_cache,
        parse_model_and_effort,
        resolve_model_family_alias,
    )
    from .process import (
        build_clean_child_env,
        check_antigravity_auth,
        check_antigravity_token_file_evidence,
        describe_antigravity_auth_source,
        invalidate_caches,
        remove_isolated_antigravity_auth,
        resolve_antigravity_binary,
        resolve_hermes_antigravity_home,
        run_isolated_antigravity_login,
        setup_isolated_home,
        sync_updated_isolated_tokens,
    )
    from .usage import fetch_antigravity_usage, invalidate_usage_cache
else:
    import os
    import sys

    _plugin_dir = os.path.dirname(os.path.abspath(__file__))
    if _plugin_dir not in sys.path:
        sys.path.insert(0, _plugin_dir)

    from models import (  # type: ignore[no-redef]
        _FALLBACK_FAMILIES,
        _FALLBACK_MODELS,
        _MODEL_CAPABILITIES,
        DEFAULT_MODEL,
        EFFORT_LEVELS,
        MODEL_ALIASES,
        MODEL_CAPABILITIES,
        get_annotated_models,
        get_available_models,
        get_model_catalog,
        invalidate_model_catalog_cache,
        parse_model_and_effort,
        resolve_model_family_alias,
    )
    from process import (  # type: ignore[no-redef]
        build_clean_child_env,
        check_antigravity_auth,
        check_antigravity_token_file_evidence,
        describe_antigravity_auth_source,
        invalidate_caches,
        remove_isolated_antigravity_auth,
        resolve_antigravity_binary,
        resolve_hermes_antigravity_home,
        run_isolated_antigravity_login,
        setup_isolated_home,
        sync_updated_isolated_tokens,
    )
    from usage import fetch_antigravity_usage, invalidate_usage_cache  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

PROVIDER_NAME = "antigravity-oauth"
PROVIDER_ALIASES = (
    "antigravity",
    "agy",
    "agy-oauth",
    "antigravity-subscription",
    "antigravity-direct",
    "antigravity-subscription-directsdk",
)


class AntigravityOAuthProfile(ProviderProfile):
    """Hermes `ProviderProfile` bridging Google Antigravity OAuth subscriptions via `agy`."""

    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        dataclass_fields = getattr(ProviderProfile, "__dataclass_fields__", None)
        if dataclass_fields is not None:
            base_kwargs = {k: v for k, v in kwargs.items() if k in dataclass_fields}
            extra_kwargs = {k: v for k, v in kwargs.items() if k not in dataclass_fields}
        else:
            base_kwargs = kwargs
            extra_kwargs = {}

        super().__init__(*args, **base_kwargs)

        for k, v in extra_kwargs.items():
            setattr(self, k, v)

        # Ensure required callable hooks are always bound on self
        if getattr(self, "auth_handler", None) is None:
            self.auth_handler = self._handle_auth
        if getattr(self, "classify_api_error", None) is None:
            self.classify_api_error = self._classify_error
        if getattr(self, "setup_reasoning_efforts", None) is None:
            self.setup_reasoning_efforts = self.supported_reasoning_efforts
        if getattr(self, "account_status", None) is None:
            self.account_status = self._account_status_card
        if getattr(self, "picker_catalog", None) is None:
            self.picker_catalog = self._picker_catalog_hook
        if getattr(self, "invalidate_caches", None) is None:
            self.invalidate_caches = self.invalidate_all_caches

    def invalidate_all_caches(self) -> None:
        """Clear all cached binary paths, keyring auth verdicts, model catalogs, and usage snapshots."""
        invalidate_caches()

    def create_client(
        self,
        credentials: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        """Construct an AntigravityClient instance lazily."""
        binary = resolve_antigravity_binary()
        if __package__:
            from .client import AntigravityClient
        else:
            from client import AntigravityClient
        return AntigravityClient(binary=binary, cwd=None, timeout=timeout)

    def _account_status_card(self) -> dict[str, Any]:
        """Subprocess- and network-free status for the Desktop/Dashboard Accounts tab."""
        has_token, source = check_antigravity_token_file_evidence()
        if not has_token:
            return {"logged_in": False, "source": None}

        return {
            "logged_in": True,
            "source": "antigravity_oauth",
            "source_label": source or "Google Antigravity OAuth Token",
            "token_preview": "",  # Zero secret exfiltration: empty string
            "expires_at": None,
            "has_refresh_token": True,
        }

    def account_status(self) -> dict[str, Any]:
        """Subprocess- and network-free status for the Desktop/Dashboard Accounts tab."""
        return self._account_status_card()

    def external_auth_evidence(self) -> tuple[bool, str | None] | None:
        """Fast subprocess-free check for an OAuth token file on disk."""
        has_token, source = check_antigravity_token_file_evidence()
        return (has_token, source) if has_token else (False, None)

    def refresh_runtime_credentials(self, *, reason: str = "") -> tuple[str, str | None] | None:
        """Runtime credential refresh hook for Hermes core."""
        has_token, _ = check_antigravity_token_file_evidence()
        if has_token:
            return ("", None)
        return None

    def is_stale_credential_error(
        self,
        *,
        status_code: int | None = None,
        message: str = "",
        **kwargs: Any,
    ) -> bool:
        """Determine whether an API error indicates expired or invalid credentials."""
        msg = (message or "").lower()
        return any(
            pat in msg
            for pat in (
                "oauth token expired",
                "authentication required",
                "authentication failed",
                "please sign in",
                "unauthenticated",
                "invalid_grant",
                "not authenticated",
                "no google antigravity oauth credentials",
            )
        )

    def resolve_aux_model(self, *, vision: bool = False) -> str:
        """Live cheap model id for auxiliary tasks (compression, titles, summarization)."""
        return DEFAULT_MODEL

    def default_vision_model(self) -> str | None:
        """Provider-specific vision default for multimodal dispatch."""
        return DEFAULT_MODEL

    def get_max_tokens(self, model: str | None = None) -> int | None:
        """Output completion cap per model family."""
        if not model:
            return 65536
        m = model.lower()
        if "gemini" in m:
            return 65536
        if "claude" in m:
            return 8192
        if "gpt-oss" in m:
            return 4096
        return 65536

    def get_usage_cost(self, model: str, usage: Any = None) -> Any | None:
        """Subscription models do not incur per-token list prices."""
        return None

    def normalize_model_id(self, model: str, *, api_key: str = "") -> str | None:
        """Normalize user-requested model strings by stripping prefixes and resolving aliases."""
        cleaned = (model or "").strip()
        for prefix in ("antigravity-oauth/", "antigravity/", "agy/", "antigravity-subscription-directsdk/"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
                break
        if not cleaned:
            return DEFAULT_MODEL
        _, families = get_model_catalog()
        base, effort = parse_model_and_effort(cleaned, families=families)
        resolved_base = resolve_model_family_alias(base, families)
        if effort:
            return f"{resolved_base}-{effort}"
        return resolved_base

    def invalidate_catalog_cache(self) -> None:
        """Invoked by Hermes Core on /model --refresh."""
        invalidate_model_catalog_cache()
        invalidate_caches()

    def _picker_catalog_hook(self, force_refresh: bool = False) -> list[str]:
        """Catalog hook consulted by Hermes models.py before generic fallback."""
        if force_refresh:
            invalidate_model_catalog_cache()
        return get_available_models()

    def missing_credentials_hint(self) -> str:
        """Actionable instructions when Antigravity OAuth credentials are missing."""
        return (
            "Google Antigravity OAuth credentials not found.\n"
            "  1. Install Google Antigravity from https://antigravity.google/download (provides `agy`)\n"
            "  2. Authenticate your subscription via `hermes auth add antigravity-oauth` or `agy acp --login`"
        )

    def setup_status(self) -> dict[str, Any]:
        """Interactive `hermes model` / `hermes setup model` status with inline OAuth login command."""
        binary = resolve_antigravity_binary()
        if not binary:
            detail = (
                "Google Antigravity CLI (`agy`) is not installed or not on PATH. "
                "Install from https://antigravity.google/download or set ANTIGRAVITY_BINARY."
            )
            return {
                "available": False,
                "logged_in": False,
                "ready": False,
                "binary": "",
                "detail": detail,
                "reason": detail,
                "hint": detail,
            }

        if not check_antigravity_auth():
            detail = "Not signed in to Google Antigravity OAuth. Run `agy acp --login` or `hermes auth add antigravity-oauth`."
            login_cmd = [binary, "acp", "--login"]
            return {
                "available": True,
                "logged_in": False,
                "ready": False,
                "binary": binary,
                "detail": detail,
                "reason": detail,
                "hint": detail,
                "login_command": login_cmd,
                "login_cmd": login_cmd,
                "login_label": "Sign in to Google Antigravity via browser OAuth (agy acp --login)",
            }

        source = describe_antigravity_auth_source() or "Google Antigravity OAuth"
        return {
            "available": True,
            "logged_in": True,
            "ready": True,
            "binary": binary,
            "plan": source,
            "detail": f"Authenticated via {source}",
            "reason": f"Authenticated via {source}",
        }

    def _handle_auth(self, action: str, args: Any = None) -> bool:
        """Handle `hermes auth add|status|refresh|logout antigravity-oauth`."""
        act = (action or "status").strip().lower()
        binary = resolve_antigravity_binary()

        if act == "status":
            print(f"Provider: {self.name}")
            print(f"Binary:   {binary or 'NOT FOUND (install from https://antigravity.google/download)'}")
            source = describe_antigravity_auth_source()
            if source:
                print(f"Status:   Authenticated ({source})")
            else:
                print("Status:   Not authenticated")
                print(f"Hint:     {self.missing_credentials_hint()}")
            return True

        if act in ("add", "login"):
            if not binary:
                raise AuthError(
                    "Google Antigravity CLI (`agy`) was not found on PATH. "
                    "Install Antigravity from https://antigravity.google/download or set ANTIGRAVITY_BINARY.",
                    provider=self.name,
                    relogin_required=False,
                )
            hermes_home = resolve_hermes_antigravity_home()
            print(
                f"Launching isolated Google Antigravity OAuth login for Hermes "
                f"(profile: {hermes_home}) via `{binary} acp --login`..."
            )
            returncode = run_isolated_antigravity_login(binary)
            invalidate_caches()
            invalidate_model_catalog_cache()
            invalidate_usage_cache()
            if returncode != 0 and not check_antigravity_auth():
                raise AuthError(
                    f"`{binary} acp --login` exited with status {returncode} and no OAuth credentials were found.",
                    provider=self.name,
                    relogin_required=True,
                )
            source = describe_antigravity_auth_source()
            print(f"Authenticated successfully ({source or 'Google Antigravity OAuth'}).")
            return True

        if act == "refresh":
            invalidate_caches()
            invalidate_model_catalog_cache()
            invalidate_usage_cache()
            source = describe_antigravity_auth_source()
            if not source:
                raise AuthError(
                    "No Google Antigravity OAuth credentials found to refresh. "
                    "Run `hermes auth add antigravity-oauth` to sign in.",
                    provider=self.name,
                    relogin_required=True,
                )
            models = get_available_models(binary)
            print(f"Refreshed {self.name}: {source} ({len(models)} models available).")
            return True

        if act in ("logout", "remove"):
            removed = remove_isolated_antigravity_auth()
            invalidate_caches()
            invalidate_model_catalog_cache()
            invalidate_usage_cache()
            if removed:
                print(
                    f"Removed Hermes-isolated Antigravity OAuth token ({removed[0]}). "
                    "Your global `agy` CLI account was not modified."
                )
            else:
                print(
                    "No Hermes-isolated Antigravity token found. To sign out of your global `agy` CLI account, "
                    "run `agy` and select logout, or remove ~/.gemini/antigravity-cli/jetski-standalone-oauth-token "
                    "(or the `gemini:antigravity` OS keyring entry)."
                )
            return True

        raise ValueError(f"Unsupported auth action for {self.name}: {action!r}")

    def discover_models(
        self,
        credentials: dict[str, Any] | None = None,
        *,
        quiet: bool = False,
    ) -> list[dict[str, Any]]:
        """Return annotated model rows (`id`, `label`, `note`) for `hermes model`."""
        return get_annotated_models()

    def fetch_models(self, **kwargs: Any) -> list[str]:
        """Return flat list of available model IDs."""
        return get_available_models()

    def supported_reasoning_efforts(self, model: str) -> tuple[str, ...] | None:
        """Return valid reasoning effort levels for `model`."""
        _, families = get_model_catalog()
        base, _ = parse_model_and_effort(model, families=families)
        base = resolve_model_family_alias(base, families)
        if base in families:
            return families[base]
        return EFFORT_LEVELS

    def build_api_kwargs_extras(
        self,
        model: str = "",
        *,
        reasoning_config: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        reasoning_effort: str = "",
        **context: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Provider-specific kwargs split between `(extra_body_additions, top_level_kwargs)`."""
        raw = (reasoning_effort or "").strip().lower()
        if not raw and isinstance(reasoning_config, dict):
            if reasoning_config.get("enabled") is False:
                raw = "none"
            else:
                raw = str(reasoning_config.get("effort") or reasoning_config.get("reasoning_effort") or "").strip().lower()
        if not raw and isinstance(config, dict):
            raw = str(config.get("reasoning_effort") or "").strip().lower()

        if not raw or raw in ("auto", "default"):
            return {}, {}

        if raw in ("none", "minimal", "low"):
            norm = "low"
        elif raw == "medium":
            norm = "medium"
        elif raw in ("high", "xhigh", "max"):
            norm = raw
        else:
            return {}, {}

        return {"reasoning_effort": norm}, {"reasoning_effort": norm}

    def get_model_context_length(
        self,
        model: str,
        *,
        base_url: str = "",
        api_key: str = "",
    ) -> int | None:
        """Return known context window sizes for Antigravity model families."""
        _, families = get_model_catalog()
        base, _ = parse_model_and_effort(model, families=families)
        base = resolve_model_family_alias(base, families).lower()

        if base.startswith("gemini-"):
            return 1_000_000
        if base.startswith("claude-"):
            return 200_000
        if "gpt-oss" in base:
            return 128_000
        return None

    def _classify_error(
        self,
        error: Exception,
        *,
        status_code: int | None = None,
        error_code: str = "",
        message: str = "",
        body: Any = None,
        model: str = "",
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Classify Antigravity-specific errors for Hermes failover and recovery."""
        if __package__:
            from .client import classify_antigravity_error
        else:
            from client import classify_antigravity_error
        return classify_antigravity_error(
            error,
            status_code=status_code,
            error_code=error_code,
            message=message,
            body=body,
            model=model,
            **kwargs,
        )

    def fetch_account_usage(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Query Antigravity subscription quota via `agy -p '/usage' --output-format json`."""
        return fetch_antigravity_usage()


AntigravityProfile = AntigravityOAuthProfile

antigravity_oauth_profile = AntigravityOAuthProfile(
    name=PROVIDER_NAME,
    aliases=PROVIDER_ALIASES,
    display_name="Google Antigravity OAuth",
    description="Use your Google Antigravity subscription via official OAuth CLI (agy)",
    signup_url="https://antigravity.google/",
    base_url="antigravity://local-oauth-cli",
    api_mode="chat_completions",
    auth_type="external_process",
    supports_streaming=True,
    supports_vision=True,
    supports_vision_tool_messages=True,
    supports_health_check=False,
    supports_model_listing=False,
    process_command="agy",
    process_args=("--output-format", "stream-json"),
    process_command_env_vars=("ANTIGRAVITY_BINARY", "AGY_CLI_PATH"),
    login_args=("acp", "--login"),
    default_aux_model=DEFAULT_MODEL,
    model_aliases=dict(MODEL_ALIASES),
    fallback_models=tuple(_FALLBACK_MODELS),
    static_models=tuple(_FALLBACK_MODELS),
    catalog_aliases=True,
    catalog_credential_files=(
        "~/.gemini/antigravity-cli/jetski-standalone-oauth-token",
        "~/.gemini/antigravity-cli/antigravity-oauth-token",
    ),
    model_capabilities=dict(MODEL_CAPABILITIES),
    account_card={
        "name": "Google Antigravity Subscription",
        "flow": "external",
        "cli_command": "hermes auth add antigravity-oauth",
        "docs_url": "https://antigravity.google",
    },
    unsupported_response_formats=("json_schema",),
)

antigravity_profile = antigravity_oauth_profile

register_provider(antigravity_oauth_profile)


def __getattr__(name: str) -> Any:
    """Lazy export resolver (PEP 562) to avoid eager loading of client and stream at CLI startup."""
    if name in ("AntigravityClient", "classify_antigravity_error"):
        if __package__:
            from . import client as _client
        else:
            import client as _client
        return getattr(_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AntigravityClient",
    "AntigravityOAuthProfile",
    "AntigravityProfile",
    "DEFAULT_MODEL",
    "EFFORT_LEVELS",
    "MODEL_ALIASES",
    "MODEL_CAPABILITIES",
    "PROVIDER_ALIASES",
    "PROVIDER_NAME",
    "_MODEL_CAPABILITIES",
    "antigravity_oauth_profile",
    "antigravity_profile",
    "build_clean_child_env",
    "check_antigravity_auth",
    "check_antigravity_token_file_evidence",
    "classify_antigravity_error",
    "describe_antigravity_auth_source",
    "fetch_antigravity_usage",
    "get_annotated_models",
    "get_available_models",
    "get_model_catalog",
    "invalidate_caches",
    "invalidate_model_catalog_cache",
    "invalidate_usage_cache",
    "parse_model_and_effort",
    "remove_isolated_antigravity_auth",
    "resolve_antigravity_binary",
    "resolve_hermes_antigravity_home",
    "resolve_model_family_alias",
    "run_isolated_antigravity_login",
    "setup_isolated_home",
    "sync_updated_isolated_tokens",
]
