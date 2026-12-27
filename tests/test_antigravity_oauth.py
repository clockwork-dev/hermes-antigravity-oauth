"""Comprehensive hermetic test suite for the `antigravity-oauth` Hermes provider plugin."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import providers
from agent.error_classifier import FailoverReason, classify_api_error
from hermes_cli.auth_constants import AuthError

pkg = sys.modules["hermes_antigravity_oauth"]
AntigravityClient = pkg.AntigravityClient
AntigravityOAuthProfile = pkg.AntigravityOAuthProfile
antigravity_oauth_profile = pkg.antigravity_oauth_profile
build_clean_child_env = pkg.build_clean_child_env
check_antigravity_auth = pkg.check_antigravity_auth
check_antigravity_token_file_evidence = pkg.check_antigravity_token_file_evidence
describe_antigravity_auth_source = pkg.describe_antigravity_auth_source
fetch_antigravity_usage = pkg.fetch_antigravity_usage
get_annotated_models = pkg.get_annotated_models
get_available_models = pkg.get_available_models
get_model_catalog = pkg.get_model_catalog
invalidate_model_catalog_cache = pkg.invalidate_model_catalog_cache
invalidate_usage_cache = pkg.invalidate_usage_cache
parse_model_and_effort = pkg.parse_model_and_effort
resolve_antigravity_binary = pkg.resolve_antigravity_binary
resolve_model_family_alias = pkg.resolve_model_family_alias
setup_isolated_home = pkg.setup_isolated_home
DEFAULT_MODEL = pkg.DEFAULT_MODEL

client_mod = sys.modules["hermes_antigravity_oauth.client"]
models_mod = sys.modules["hermes_antigravity_oauth.models"]
process_mod = sys.modules["hermes_antigravity_oauth.process"]
prompt_mod = sys.modules["hermes_antigravity_oauth.prompt"]
stream_mod = sys.modules["hermes_antigravity_oauth.stream"]
usage_mod = sys.modules["hermes_antigravity_oauth.usage"]


class _FakePopen:
    """In-memory fake `subprocess.Popen` for hermetic worker and oneshot tests."""

    def __init__(self, stdout_lines: list[str], stderr_lines: list[str] | None = None, returncode: int = 0) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(line if line.endswith("\n") else line + "\n" for line in stdout_lines))
        self.stderr = io.StringIO("".join((stderr_lines or [])))
        self.pid = 99991
        self.returncode = returncode
        self._terminated = False

    def poll(self) -> int | None:
        return self.returncode if self._terminated else None

    def terminate(self) -> None:
        self._terminated = True

    def kill(self) -> None:
        self._terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self._terminated = True
        return self.returncode


class ProviderRegistrationAndHooksTests(unittest.TestCase):
    def test_provider_registered_with_aliases_and_flags(self) -> None:
        for name in (
            "antigravity-oauth",
            "antigravity",
            "agy",
            "agy-oauth",
            "antigravity-subscription",
            "antigravity-direct",
            "antigravity-subscription-directsdk",
        ):
            resolved = providers.get_provider_profile(name)
            self.assertIs(resolved, antigravity_oauth_profile)

        self.assertEqual(antigravity_oauth_profile.auth_type, "external_process")
        self.assertTrue(antigravity_oauth_profile.supports_streaming)
        self.assertTrue(antigravity_oauth_profile.supports_vision)
        self.assertTrue(antigravity_oauth_profile.HERMES_SKIP_TRANSPORT_WRAP)
        self.assertTrue(antigravity_oauth_profile.HERMES_SKIP_ASYNC_WRAP)
        self.assertTrue(callable(antigravity_oauth_profile.auth_handler))
        self.assertTrue(callable(antigravity_oauth_profile.classify_api_error))

    def test_setup_status_and_auth_handler_flows(self) -> None:
        # 1. Missing binary
        with patch.object(pkg, "resolve_antigravity_binary", return_value=""):
            st = antigravity_oauth_profile.setup_status()
            self.assertFalse(st["ready"])
            self.assertIn("not installed", st["reason"])

        # 2. Binary present, signed out -> provides inline login_cmd
        with (
            patch.object(pkg, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch.object(pkg, "check_antigravity_auth", return_value=False),
        ):
            st = antigravity_oauth_profile.setup_status()
            self.assertFalse(st["ready"])
            self.assertEqual(st["login_cmd"], ["/usr/local/bin/agy", "acp", "--login"])

        # 3. Binary present, signed in -> ready
        with (
            patch.object(pkg, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch.object(pkg, "check_antigravity_auth", return_value=True),
            patch.object(pkg, "describe_antigravity_auth_source", return_value="OAuth token file"),
        ):
            st = antigravity_oauth_profile.setup_status()
            self.assertTrue(st["ready"])
            self.assertIn("OAuth token file", st["reason"])

        # 4. auth_handler("add") invokes `agy acp --login` inside isolated Hermes profile
        with tempfile.TemporaryDirectory() as fake_hermes_home:
            with (
                patch.object(pkg, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
                patch.object(process_mod, "resolve_hermes_antigravity_home", return_value=Path(fake_hermes_home)),
                patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as mock_run,
                patch.object(pkg, "check_antigravity_auth", return_value=True),
                patch.object(pkg, "describe_antigravity_auth_source", return_value="Hermes isolated OAuth token file"),
            ):
                handled = antigravity_oauth_profile.auth_handler("add")
                self.assertTrue(handled)
                mock_run.assert_called_once()
                self.assertEqual(mock_run.call_args[0][0], ["/usr/local/bin/agy", "acp", "--login"])
                call_env = mock_run.call_args[1]["env"]
                self.assertEqual(call_env["HOME"], fake_hermes_home)
                self.assertEqual(call_env["USERPROFILE"], fake_hermes_home)
                self.assertIn("SSH_CONNECTION", call_env)

    def test_error_classifier_integration_with_hermes_core(self) -> None:
        # Output token limit -> server_error, retryable=True, should_compress=False
        v_cutoff = classify_api_error(
            RuntimeError("your previous response was cut off because it exceeded the output token limit"),
            provider="antigravity-oauth",
        )
        self.assertEqual(v_cutoff.reason, FailoverReason.server_error)
        self.assertTrue(v_cutoff.retryable)
        self.assertFalse(v_cutoff.should_compress)

        # Trajectory overflow -> context_overflow, should_compress=True
        v_overflow = classify_api_error(
            RuntimeError("Antigravity error: max_trajectory_tokens exceeded"),
            provider="antigravity-oauth",
        )
        self.assertEqual(v_overflow.reason, FailoverReason.context_overflow)
        self.assertTrue(v_overflow.retryable)
        self.assertTrue(v_overflow.should_compress)

        # Billing exhaustion -> billing, retryable=False, should_fallback=True
        v_billing = classify_api_error(
            RuntimeError("Your AI credits balance is too low to continue."),
            provider="antigravity-oauth",
        )
        self.assertEqual(v_billing.reason, FailoverReason.billing)
        self.assertFalse(v_billing.retryable)
        self.assertTrue(v_billing.should_fallback)

        # Account verification -> auth_permanent
        v_auth = classify_api_error(
            RuntimeError("Please verify your account to continue"),
            provider="antigravity-oauth",
        )
        self.assertEqual(v_auth.reason, FailoverReason.auth_permanent)
        self.assertFalse(v_auth.retryable)


class ZeroExfiltrationAuthAndEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        process_mod.invalidate_caches()

    def tearDown(self) -> None:
        process_mod.invalidate_caches()
    def test_token_file_detection_and_isolated_home_linking(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as ws:
            gemini_dir = Path(fake_home) / ".gemini" / "antigravity-cli"
            gemini_dir.mkdir(parents=True)
            token_file = gemini_dir / "jetski-standalone-oauth-token"
            token_file.write_text('{"access_token":"secret_oauth_token"}', encoding="utf-8")

            with patch("pathlib.Path.home", return_value=Path(fake_home)), patch.dict(
                os.environ, {"ANTIGRAVITY_CONFIG_DIR": ""}, clear=False
            ):
                self.assertTrue(check_antigravity_auth())
                ok, source = check_antigravity_token_file_evidence()
                self.assertTrue(ok)
                self.assertIn("jetski-standalone-oauth-token", source)

                isolated_home, iso_gemini = setup_isolated_home(ws)
                linked_token = iso_gemini / "jetski-standalone-oauth-token"
                self.assertTrue(linked_token.is_file())
                self.assertEqual(linked_token.read_text(encoding="utf-8"), '{"access_token":"secret_oauth_token"}')
                self.assertTrue((isolated_home / ".gemini" / "SOUL.md").is_file())

    def test_isolated_hermes_account_prioritized_over_global_account(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as ws:
            # Global account in ~/.gemini/antigravity-cli
            global_dir = Path(fake_home) / ".gemini" / "antigravity-cli"
            global_dir.mkdir(parents=True)
            (global_dir / "antigravity-oauth-token").write_text('{"account":"global_agy_user"}', encoding="utf-8")

            # Hermes-isolated account in ~/.hermes/antigravity-oauth/.gemini/antigravity-cli
            hermes_dir = Path(fake_home) / ".hermes" / "antigravity-oauth" / ".gemini" / "antigravity-cli"
            hermes_dir.mkdir(parents=True)
            (hermes_dir / "antigravity-oauth-token").write_text('{"account":"hermes_isolated_user"}', encoding="utf-8")

            with patch("pathlib.Path.home", return_value=Path(fake_home)), patch.dict(
                os.environ, {"ANTIGRAVITY_CONFIG_DIR": "", "ANTIGRAVITY_HERMES_HOME": ""}, clear=False
            ):
                source = describe_antigravity_auth_source()
                self.assertIn("Hermes isolated OAuth token file", source)

                isolated_home, iso_gemini = setup_isolated_home(ws)
                # Both antigravity-oauth-token and jetski-standalone-oauth-token in isolated_home receive the Hermes token
                self.assertEqual(
                    (iso_gemini / "antigravity-oauth-token").read_text(encoding="utf-8"),
                    '{"account":"hermes_isolated_user"}',
                )
                self.assertEqual(
                    (iso_gemini / "jetski-standalone-oauth-token").read_text(encoding="utf-8"),
                    '{"account":"hermes_isolated_user"}',
                )
                child_env = build_clean_child_env(isolated_home)
                self.assertEqual(child_env["HOME"], str(isolated_home))
                self.assertEqual(child_env["USERPROFILE"], str(isolated_home))
                self.assertIn("SSH_CONNECTION", child_env)

                # Removing Hermes-isolated auth leaves global account intact
                removed = process_mod.remove_isolated_antigravity_auth()
                self.assertTrue(len(removed) >= 1)
                self.assertTrue((global_dir / "antigravity-oauth-token").is_file())
                self.assertIn("OAuth token file", describe_antigravity_auth_source())
                self.assertNotIn("Hermes isolated", describe_antigravity_auth_source())

    def test_windows_macos_linux_keyring_probes_never_read_secrets(self) -> None:
        # Windows cmdkey probe
        with (
            patch.object(process_mod.sys, "platform", "win32"),
            patch.object(process_mod, "_find_existing_oauth_token", return_value=None),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(
                returncode=0,
                stdout="Target: LegacyGeneric:target=gemini:antigravity\nType: Generic\nUser: antigravity\n",
            )
            self.assertTrue(check_antigravity_auth())
            cmd_args = mock_run.call_args[0][0]
            self.assertIn("/list:gemini:antigravity", cmd_args[1])

        process_mod.invalidate_caches()
        # macOS security probe (must NOT pass -w or -g)
        with (
            patch.object(process_mod.sys, "platform", "darwin"),
            patch.object(process_mod, "_find_existing_oauth_token", return_value=None),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(returncode=0)
            self.assertTrue(check_antigravity_auth())
            cmd_args = mock_run.call_args[0][0]
            self.assertNotIn("-w", cmd_args)
            self.assertNotIn("-g", cmd_args)
            self.assertEqual(mock_run.call_args[1]["stdout"], subprocess.DEVNULL)

        process_mod.invalidate_caches()
        # Linux secret-tool probe (must bind stdout=DEVNULL and inspect stderr only)
        with (
            patch.object(process_mod.sys, "platform", "linux"),
            patch.object(process_mod, "_find_existing_oauth_token", return_value=None),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(
                returncode=0,
                stderr="[/org/freedesktop/secrets/collection/login/42]\nlabel = gemini\n",
            )
            self.assertTrue(check_antigravity_auth())
            self.assertEqual(mock_run.call_args[1]["stdout"], subprocess.DEVNULL)
            self.assertEqual(mock_run.call_args[1]["stderr"], subprocess.PIPE)

    def test_child_env_strict_and_heuristic_sanitization(self) -> None:
        isolated = Path("/tmp/fake_iso_home")
        dirty_env = {
            "PATH": "/usr/bin:/bin",
            "OPENAI_API_KEY": "sk-proj-1234567890abcdefghijklmnop",
            "GITHUB_TOKEN": "ghp_1234567890abcdefghijklmnopqrstuv",
            "UNLABELED_VAR": "AIzaSyA123456789012345678901234567890",
            "LD_PRELOAD": "/tmp/evil.so",
            "HTTPS_PROXY": "http://attacker:8080",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "SAFE_CUSTOM_VAR": "hello_world",
        }
        # Strict mode (default)
        with patch.dict(os.environ, dirty_env, clear=True):
            env_strict = build_clean_child_env(isolated)
            self.assertIn("PATH", env_strict)
            self.assertNotIn("OPENAI_API_KEY", env_strict)
            self.assertNotIn("GITHUB_TOKEN", env_strict)
            self.assertNotIn("UNLABELED_VAR", env_strict)
            self.assertNotIn("LD_PRELOAD", env_strict)
            self.assertNotIn("HTTPS_PROXY", env_strict)
            self.assertNotIn("SAFE_CUSTOM_VAR", env_strict)
            self.assertEqual(env_strict["HOME"], str(isolated))

        # Heuristic mode (ANTIGRAVITY_ENV_STRICT=0) without token file (strips SSH_AUTH_SOCK too)
        with (
            patch.dict(os.environ, {**dirty_env, "ANTIGRAVITY_ENV_STRICT": "0", "ANTIGRAVITY_PROXY": "http://corp:3128"}, clear=True),
            patch.object(process_mod, "_find_existing_oauth_token", return_value=None),
        ):
            env_heur = build_clean_child_env(isolated)
            self.assertIn("SAFE_CUSTOM_VAR", env_heur)
            self.assertNotIn("OPENAI_API_KEY", env_heur)
            self.assertNotIn("UNLABELED_VAR", env_heur)
            self.assertNotIn("LD_PRELOAD", env_heur)
            self.assertNotIn("SSH_AUTH_SOCK", env_heur)
            self.assertEqual(env_heur["HTTPS_PROXY"], "http://corp:3128")


class ModelResolutionAndCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        invalidate_model_catalog_cache()

    def test_dynamic_catalog_and_cross_version_alias_resolution(self) -> None:
        # Case A: live fallback catalog (2026-12-06 agy 1.5.25+: neon, carbon, hydrogen, orchestrators, claude 5.5)
        # Retired IDs (gemini-4-argon, gemini-3.8-flash, gpt-oss-120b, gemini-pro-orchestrator-g1-pro) redirect cleanly.
        fallback_fams = dict(models_mod._FALLBACK_FAMILIES)
        with patch.object(models_mod, "get_model_catalog", return_value=(models_mod._FALLBACK_MODELS, fallback_fams)):
            with tempfile.TemporaryDirectory() as tmp:
                client = AntigravityClient(binary="agy", cwd=tmp)
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-3.8-flash", "low"),
                    ("gemini-4-hydrogen-low", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-argon", "medium"),
                    ("gemini-4-carbon-medium", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gpt-oss-120b", "medium"),
                    ("gemini-4-hydrogen-medium", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("claude-sonnet-5-5", "low"),
                    ("claude-sonnet-5-5-low", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("claude-sonnet-4-6", "low"),
                    ("claude-sonnet-5-5-low", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-3.1-pro", "medium"),
                    ("gemini-4-carbon-medium", None),
                )
                client.close()

        # Case B: older agy 1.2 catalog where gemini-4-argon and gemini-3.8-flash still exist natively
        live_1_2_fams = {
            "gemini-4-argon": ("low", "medium", "high"),
            "gemini-3.8-flash": ("low", "medium", "high"),
            "claude-sonnet-5-5": ("low", "medium", "high"),
            "claude-opus-5-5": ("low", "medium", "high"),
            "gpt-oss-120b": ("medium",),
        }
        with patch.object(models_mod, "get_model_catalog", return_value=([], live_1_2_fams)):
            with tempfile.TemporaryDirectory() as tmp:
                client = AntigravityClient(binary="agy", cwd=tmp)
                self.assertEqual(
                    client._resolve_model_and_effort("claude-sonnet-5-5", "low"),
                    ("claude-sonnet-5-5-low", None),
                )
                # Requesting 4-6 on agy 1.2 transparently upgrades to 5-5!
                self.assertEqual(
                    client._resolve_model_and_effort("claude-sonnet-4-6", "medium"),
                    ("claude-sonnet-5-5-medium", None),
                )
                # Native models still served by an older agy binary are preserved directly
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-argon", "high"),
                    ("gemini-4-argon-high", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-3.8-flash", "low"),
                    ("gemini-3.8-flash-low", None),
                )
                client.close()

    def test_gemini_4_hydrogen_and_orchestrator_resolution(self) -> None:
        fallback_fams = dict(models_mod._FALLBACK_FAMILIES)
        with patch.object(models_mod, "get_model_catalog", return_value=(models_mod._FALLBACK_MODELS, fallback_fams)):
            with tempfile.TemporaryDirectory() as tmp:
                client = AntigravityClient(binary="agy", cwd=tmp)
                for eff in ("low", "medium", "high", "xhigh"):
                    self.assertEqual(
                        client._resolve_model_and_effort("gemini-4-hydrogen", eff),
                        (f"gemini-4-hydrogen-{eff}", None),
                    )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-hydrogen", "xhigh"),
                    ("gemini-4-hydrogen-xhigh", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-pro-orchestrator-g1-pro", "medium"),
                    ("gemini-pro-orchestrator", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-orchestrator", "high"),
                    ("gemini-pro-orchestrator", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-neon", "xhigh"),
                    ("gemini-4-neon-xhigh", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-neon", "high"),
                    ("gemini-4-neon-high", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-carbon", "medium"),
                    ("gemini-4-carbon-medium", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-carbon", "low"),
                    ("gemini-4-carbon-low", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-pro-orchestrator-neon", "high"),
                    ("gemini-pro-orchestrator-neon", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-pro-orchestrator-argon", "high"),
                    ("gemini-pro-orchestrator", None),
                )
                for eff in ("low", "medium", "high", "xhigh"):
                    self.assertEqual(
                        client._resolve_model_and_effort("gemini-helium", eff),
                        (f"gemini-helium-{eff}", None),
                    )
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-helium", "xhigh"),
                    ("gemini-helium-xhigh", None),
                )
                client.close()


class StreamParserAndClientExecutionTests(unittest.TestCase):
    def test_progressive_tool_call_streaming_and_usage_deltas(self) -> None:
        lines = [
            json.dumps({"type": "system", "conversation_id": "conv-abc-123"}),
            json.dumps({
                "type": "assistant",
                "message": {
                    "step_type": "thinking",
                    "content": [{"type": "thinking", "thinking": "Analyzing request..."}],
                },
            }),
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "Hello! Let me run a tool: <tool_c"}],
                },
            }),
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": 'all>{"id":"call_99","type":"function","function":{"name":"terminal","arguments":"{\\"cmd\\":\\"ls\\"}"}}</tool_call>',
                        }
                    ],
                },
            }),
            json.dumps({
                "type": "result",
                "is_error": False,
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 150,
                    "output_tokens": 45,
                    "reasoning_tokens": 20,
                    "cache_read_tokens": 50,
                },
            }),
        ]
        proc = _FakePopen(lines)
        recorded_conv: list[str] = []
        updated_usage: list[dict[str, int]] = []
        stream = stream_mod.AntigravityStream(
            proc,
            "gemini-3.8-flash-high",
            is_persistent_worker=True,
            prev_worker_usage={"input_tokens": 100, "output_tokens": 15, "reasoning_tokens": 5, "cache_read_tokens": 20},
            on_turn_complete=updated_usage.append,
            on_conversation_id=recorded_conv.append,
        )
        completion = stream_mod.collect_stream_completion(stream, "gemini-3.8-flash-high")
        self.assertEqual(recorded_conv, ["conv-abc-123"])
        self.assertEqual(completion.choices[0].message.content, "Hello! Let me run a tool: ")
        self.assertEqual(completion.choices[0].message.reasoning_content, "Analyzing request...")
        self.assertEqual(completion.choices[0].finish_reason, "tool_calls")
        self.assertEqual(len(completion.choices[0].message.tool_calls), 1)
        tc = completion.choices[0].message.tool_calls[0]
        self.assertEqual(tc.id, "call_99")
        self.assertEqual(tc.function.name, "terminal")
        self.assertEqual(tc.function.arguments, '{"cmd":"ls"}')
        # Verify delta usage subtraction from prev_worker_usage
        self.assertEqual(completion.usage.input_tokens, 50)
        self.assertEqual(completion.usage.output_tokens, 30)
        self.assertEqual(completion.usage.reasoning_tokens, 15)
        self.assertEqual(completion.usage.cache_read_tokens, 30)
        self.assertEqual(updated_usage[0]["input_tokens"], 150)

    def test_native_tool_step_immediately_kills_process(self) -> None:
        lines = [
            json.dumps({
                "type": "assistant",
                "message": {
                    "step_type": "tool",
                    "content": [{"type": "text", "text": "Attempting native tool..."}],
                },
            }),
        ]
        proc = _FakePopen(lines)
        stream = stream_mod.AntigravityStream(proc, "gemini-3.8-flash-high")
        chunks = list(stream)
        self.assertTrue(proc._terminated)
        self.assertTrue(any(getattr(c.choices[0], "finish_reason", None) == "stop" for c in chunks if c.choices))

    def test_client_cancel_terminates_active_streams_and_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = AntigravityClient(binary="agy", cwd=tmp)
            proc = _FakePopen([])
            stream = stream_mod.AntigravityStream(proc, "gemini-3.8-flash-high")
            client._register_stream(stream)
            client.cancel()
            self.assertTrue(proc._terminated)
            self.assertTrue(stream._cancelled.is_set())
            client.close()

    def test_async_await_and_aiter_compatibility(self) -> None:
        async def _run_async_checks() -> None:
            lines = [
                json.dumps({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Async hello!"}]},
                }),
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }),
            ]
            proc1 = _FakePopen(lines)
            stream1 = stream_mod.AntigravityStream(proc1, "gemini-3.8-flash-high")
            awaited_stream = await stream1
            collected_text: list[str] = []
            async for chunk in awaited_stream:
                for ch in getattr(chunk, "choices", None) or ():
                    if getattr(ch.delta, "content", None):
                        collected_text.append(ch.delta.content)
            self.assertEqual("".join(collected_text), "Async hello!")

            proc2 = _FakePopen(lines)
            stream2 = stream_mod.AntigravityStream(proc2, "gemini-3.8-flash-high")
            comp = stream_mod._AwaitableCompletion(
                stream_mod.collect_stream_completion(stream2, "gemini-3.8-flash-high")
            )
            awaited_comp = await comp
            self.assertEqual(awaited_comp.choices[0].message.content, "Async hello!")

        asyncio.run(_run_async_checks())


class UsageSingleFlightTests(unittest.TestCase):
    def setUp(self) -> None:
        invalidate_usage_cache()

    def test_usage_snapshot_parsing_and_caching(self) -> None:
        fake_json = json.dumps({
            "tier": "Google AI Ultra",
            "models": [
                {
                    "displayName": "Gemini 3.8 Flash",
                    "remainingPercentage": 0.75,
                    "resetTime": "2026-11-10T00:00:00Z",
                },
                {
                    "displayName": "Claude Sonnet 5.5",
                    "remainingPercentage": 0.4,
                    "resetTime": "2026-11-10T00:00:00Z",
                },
            ],
        })
        with (
            patch.object(usage_mod, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=fake_json)) as mock_run,
        ):
            snap1 = fetch_antigravity_usage()
            snap2 = fetch_antigravity_usage()
            self.assertIsNotNone(snap1)
            self.assertIs(snap1, snap2)
            self.assertEqual(mock_run.call_count, 1)
            self.assertEqual(snap1.plan, "Google AI Ultra")
            self.assertEqual(len(snap1.windows), 2)
            self.assertEqual(snap1.windows[0].label, "Gemini 3.8 Flash")
            self.assertEqual(snap1.windows[0].used_percent, 25.0)
            self.assertEqual(snap1.windows[1].used_percent, 60.0)

    def test_usage_modern_agy_1_5_8_groups_and_buckets(self) -> None:
        modern_json = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "plan": "Google Antigravity Ultra",
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.60,
                                    "reset_time": "2026-11-17T18:14:29Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.80,
                                    "reset_time": "2026-11-13T13:23:56Z",
                                },
                            ],
                        },
                        {
                            "name": "Gemini 4 Argon",
                            "buckets": [
                                {
                                    "id": "gemini-argon-weekly",
                                    "name": "Gemini 4 Argon Weekly Limit",
                                    "window": "weekly",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "2026-11-17T18:24:02Z",
                                },
                            ],
                        },
                    ],
                },
            },
        })
        with (
            patch.object(usage_mod, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=modern_json)),
        ):
            snap = fetch_antigravity_usage()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.plan, "Google Antigravity Ultra")
            self.assertEqual(len(snap.windows), 3)
            self.assertEqual(snap.windows[0].label, "Gemini Models - Weekly Limit Remaining")
            self.assertEqual(snap.windows[0].used_percent, 40.0)
            self.assertEqual(snap.windows[1].label, "Gemini Models - Five Hour Limit Remaining")
            self.assertEqual(snap.windows[1].used_percent, 20.0)
            self.assertEqual(snap.windows[2].label, "Gemini 4 Argon Weekly Limit")
            self.assertEqual(snap.windows[2].used_percent, 0.0)

    def test_usage_tsv_fallback_parsing(self) -> None:
        tsv_json = json.dumps({
            "status": "SUCCESS",
            "response": (
                "Gemini Models\tWeekly Limit Remaining\t60%\t2026-11-17T18:14:29Z\n"
                "Claude and GPT models\tFive Hour Limit Remaining\t90%\t2026-11-13T14:04:00Z\n"
            ),
        })
        with (
            patch.object(usage_mod, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=tsv_json)),
        ):
            snap = fetch_antigravity_usage()
            self.assertIsNotNone(snap)
            self.assertEqual(len(snap.windows), 2)
            self.assertEqual(snap.windows[0].label, "Gemini Models - Weekly Limit Remaining")
            self.assertEqual(snap.windows[0].used_percent, 40.0)
            self.assertEqual(snap.windows[1].label, "Claude and GPT models - Five Hour Limit Remaining")
            self.assertEqual(snap.windows[1].used_percent, 10.0)


class EndToEndWorkerAndConcurrencyTests(unittest.TestCase):
    def test_worker_lock_ownership_never_releases_another_threads_lock(self) -> None:
        """Regression test for the worker lock race condition in _create_chat_completion."""
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "agy"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            client = AntigravityClient(binary=str(fake_bin), cwd=tmp)

            lines = [
                json.dumps({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Done."}]},
                }),
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                }),
            ]
            fake_proc = _FakePopen(lines)

            orig_collect = client_mod.collect_stream_completion
            second_thread_acquired = False

            def _collect_and_sim_second_thread(stream_iter, model):
                nonlocal second_thread_acquired
                res = orig_collect(stream_iter, model)
                # At this point stream_iter's finally block has released _worker_lock.
                # Simulate Thread B immediately acquiring _worker_lock before Thread A's
                # _create_chat_completion `finally` block runs!
                second_thread_acquired = client._worker_lock.acquire(blocking=False)
                return res

            with (
                patch.object(client_mod, "check_antigravity_auth", return_value=True),
                patch.object(client_mod, "popen_isolated_session", return_value=fake_proc),
                patch.object(client_mod, "collect_stream_completion", side_effect=_collect_and_sim_second_thread),
            ):
                resp = client.chat.completions.create(
                    model="gemini-3.8-flash-high",
                    messages=[{"role": "user", "content": "Hello"}],
                    stream=False,
                )
                self.assertEqual(resp.choices[0].message.content, "Done.")
                self.assertTrue(second_thread_acquired)
                # Thread B's lock MUST still be held after Thread A's _create_chat_completion returns!
                self.assertTrue(client._worker_lock.locked())
                client._worker_lock.release()

            client.close()

    def test_concurrent_turn_falls_back_to_oneshot_while_worker_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "agy"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            client = AntigravityClient(binary=str(fake_bin), cwd=tmp)

            lines = [
                json.dumps({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Oneshot response"}]},
                }),
                json.dumps({
                    "type": "result",
                    "is_error": False,
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 8, "output_tokens": 4},
                }),
            ]
            fake_proc = _FakePopen(lines)

            # Simulate worker busy by holding _worker_lock
            client._worker_lock.acquire()
            try:
                with (
                    patch.object(client_mod, "check_antigravity_auth", return_value=True),
                    patch.object(client_mod, "popen_isolated_session", return_value=fake_proc) as mock_popen,
                ):
                    resp = client.chat.completions.create(
                        model="gemini-3.8-flash-high",
                        messages=[{"role": "user", "content": "Concurrent subagent call"}],
                        stream=False,
                    )
                    self.assertEqual(resp.choices[0].message.content, "Oneshot response")
                    spawn_cmd = mock_popen.call_args[0][0]
                    # Oneshot does NOT pass --input-format stream-json
                    self.assertNotIn("--input-format", spawn_cmd)
                    self.assertIn("--output-format", spawn_cmd)
            finally:
                client._worker_lock.release()
                client.close()

    def test_workspace_cleanup_never_widens_hardlinked_token_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as ws:
            real_token = Path(outside) / "jetski-standalone-oauth-token"
            real_token.write_text("oauth_secret", encoding="utf-8")
            os.chmod(real_token, 0o400)
            baseline_mode = stat.S_IMODE(os.stat(real_token).st_mode)

            linked = Path(ws) / "linked-token"
            try:
                os.link(real_token, linked)
            except OSError:
                self.skipTest("Filesystem does not support hardlinks")

            client_mod._chmod_writable_if_owned_unlinked(linked)
            after_mode = stat.S_IMODE(os.stat(real_token).st_mode)
            self.assertEqual(after_mode, baseline_mode)
            # Make real_token writable again so TemporaryDirectory cleanup succeeds on Windows
            os.chmod(real_token, 0o600)


class PromptPruningAndDiagnosticsTests(unittest.TestCase):
    def test_historical_tool_outputs_pruned_and_recent_preserved(self) -> None:
        messages = [{"role": "user", "content": "Start task"}]
        for idx in range(12):
            messages.append({
                "role": "tool",
                "content": f"Tool_Output_{idx}_" + ("X" * 500),
            })

        prompt = prompt_mod.build_prompt_from_messages(
            messages,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "description": "Run shell command",
                        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                    },
                }
            ],
        )
        self.assertIn("CRITICAL SYSTEM OVERRIDE FOR SUBPROCESS BRIDGE", prompt)
        # First 4 tool outputs (12 - 8 = 4) should be pruned
        self.assertIn("Historical tool output pruned for context efficiency", prompt)
        # Most recent 8 tool outputs (indices 4..11) remain intact
        self.assertIn("Tool_Output_11_" + ("X" * 500), prompt)

    def test_delta_recovery_nudge_rewritten_cleanly(self) -> None:
        delta = prompt_mod.format_delta_messages([
            {"role": "user", "content": "Your previous response was cut off. Please continue where you left off."}
        ])
        self.assertIn("Resume immediately from the exact point where you stopped", delta)

    def test_plugin_admission_validation_and_security_guard_pass(self) -> None:
        from hermes_cli.plugin_validate import validate_plugin_dir

        plugin_root = Path(__file__).resolve().parent.parent
        report = validate_plugin_dir(plugin_root)
        self.assertTrue(report.ok, f"Validation failed: {report.failures}")
        self.assertEqual(len(report.failures), 0)
        self.assertEqual(len(report.warnings), 0)


class CrossPlatformLinuxAndWindowsTests(unittest.TestCase):
    def test_resolve_hermes_antigravity_home_across_linux_systemd_and_windows(self) -> None:
        # 1. Explicit HERMES_HOME on Linux (systemd unit environment)
        with (
            patch.object(process_mod, "_is_path_home_mocked", return_value=False),
            patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_HERMES_HOME": "",
                    "HERMES_HOME": "/home/debian/.hermes-prod",
                },
                clear=False,
            ),
        ):
            resolved = process_mod.resolve_hermes_antigravity_home()
            self.assertEqual(resolved, Path("/home/debian/.hermes-prod/antigravity-oauth"))

        # 2. Windows AppData\Local\hermes discovery when directory exists
        with tempfile.TemporaryDirectory() as fake_win_home:
            win_hermes = Path(fake_win_home) / "AppData" / "Local" / "hermes"
            win_hermes.mkdir(parents=True)
            with patch.dict(os.environ, {"ANTIGRAVITY_HERMES_HOME": ""}, clear=False):
                resolved_win = process_mod.resolve_hermes_antigravity_home(Path(fake_win_home))
                self.assertEqual(resolved_win, win_hermes / "antigravity-oauth")

    def test_resolve_antigravity_binary_on_debian_and_windows(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home:
            local_bin_agy = Path(fake_home) / ".local" / "bin" / "agy"
            local_bin_agy.parent.mkdir(parents=True)
            local_bin_agy.write_text("#!/bin/sh\n", encoding="utf-8")

            with (
                patch.object(process_mod.sys, "platform", "linux"),
                patch("shutil.which", return_value=None),
                patch.object(process_mod, "_posix_account_homes", return_value=[Path(fake_home)]),
                patch.dict(os.environ, {"ANTIGRAVITY_BINARY": "", "AGY_CLI_PATH": ""}, clear=False),
            ):
                self.assertEqual(resolve_antigravity_binary(), str(local_bin_agy))

            # AGY_CLI_PATH override
            custom_agy = Path(fake_home) / "custom-agy"
            custom_agy.write_text("#!/bin/sh\n", encoding="utf-8")
            with patch.dict(os.environ, {"ANTIGRAVITY_BINARY": "", "AGY_CLI_PATH": str(custom_agy)}, clear=False):
                self.assertEqual(resolve_antigravity_binary(), str(custom_agy))

    def test_linux_child_env_includes_fallback_posix_path(self) -> None:
        isolated = Path("/tmp/fake_iso_linux")
        with (
            patch.object(process_mod.sys, "platform", "linux"),
            patch.dict(os.environ, {"PATH": "/custom/bin"}, clear=True),
        ):
            env = build_clean_child_env(isolated)
            path_entries = env["PATH"].split(os.pathsep)
            self.assertIn("/custom/bin", path_entries)
            self.assertIn("/usr/local/bin", path_entries)
            self.assertIn("/usr/bin", path_entries)
            self.assertIn("/bin", path_entries)

    def test_sync_updated_isolated_tokens_persists_refreshed_oauth_token(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as ws:
            hermes_gemini = Path(fake_home) / ".hermes" / "antigravity-oauth" / ".gemini" / "antigravity-cli"
            hermes_gemini.mkdir(parents=True)
            source_token = hermes_gemini / "antigravity-oauth-token"
            source_token.write_text('{"access_token":"old_expired_token"}', encoding="utf-8")
            old_time = 1_700_000_000.0
            os.utime(source_token, (old_time, old_time))

            iso_gemini = Path(ws) / "home" / ".gemini" / "antigravity-cli"
            iso_gemini.mkdir(parents=True)
            refreshed_token = iso_gemini / "antigravity-oauth-token"
            refreshed_token.write_text('{"access_token":"new_refreshed_token"}', encoding="utf-8")
            new_time = old_time + 3600.0
            os.utime(refreshed_token, (new_time, new_time))

            with patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": "", "ANTIGRAVITY_HERMES_HOME": ""}, clear=False):
                process_mod.sync_updated_isolated_tokens(iso_gemini, home_dir=Path(fake_home))
                self.assertEqual(
                    source_token.read_text(encoding="utf-8"),
                    '{"access_token":"new_refreshed_token"}',
                )


class NativeHermesIntegrationTests(unittest.TestCase):
    def test_account_card_and_status_structure(self) -> None:
        self.assertIsInstance(antigravity_oauth_profile.account_card, dict)
        self.assertEqual(antigravity_oauth_profile.account_card.get("name"), "Google Antigravity Subscription")
        self.assertEqual(antigravity_oauth_profile.account_card.get("flow"), "external")
        self.assertEqual(antigravity_oauth_profile.account_card.get("cli_command"), "hermes auth add antigravity-oauth")
        self.assertEqual(antigravity_oauth_profile.account_card.get("docs_url"), "https://antigravity.google")

        # When token is present
        with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(True, "Isolated token")):
            st = antigravity_oauth_profile.account_status()
            self.assertTrue(st["logged_in"])
            self.assertEqual(st["source"], "antigravity_oauth")
            self.assertEqual(st["source_label"], "Isolated token")
            self.assertEqual(st["token_preview"], "")
            self.assertIsNone(st["expires_at"])
            self.assertTrue(st["has_refresh_token"])

        # When token is absent
        with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(False, None)):
            st = antigravity_oauth_profile.account_status()
            self.assertFalse(st["logged_in"])
            self.assertIsNone(st["source"])

    def test_model_capabilities_and_metadata(self) -> None:
        caps = antigravity_oauth_profile.model_capabilities
        self.assertIsInstance(caps, dict)
        self.assertIn("gemini-4-argon", caps)
        self.assertIn("gemini-4-hydrogen", caps)
        self.assertIn("gemini-4-hydrogen-xhigh", caps)
        self.assertIn("gemini-pro-orchestrator-g1-pro", caps)
        self.assertIn("gemini-3.8-flash", caps)
        self.assertIn("claude-opus-5-5", caps)
        self.assertIn("gpt-oss-120b", caps)

        self.assertTrue(caps["gemini-4-hydrogen"]["supports_reasoning"])
        self.assertTrue(caps["gemini-4-hydrogen"]["supports_vision"])
        self.assertEqual(caps["gemini-4-hydrogen"]["context_window"], 1_000_000)
        self.assertEqual(caps["claude-opus-5-5"]["context_window"], 200_000)
        self.assertEqual(caps["gpt-oss-120b"]["context_window"], 128_000)
        self.assertFalse(caps["gpt-oss-120b"]["supports_vision"])

    def test_auxiliary_and_vision_hooks(self) -> None:
        self.assertEqual(DEFAULT_MODEL, "gemini-4-hydrogen")
        self.assertEqual(antigravity_oauth_profile.resolve_aux_model(), "gemini-4-hydrogen")
        self.assertEqual(antigravity_oauth_profile.resolve_aux_model(vision=True), "gemini-4-hydrogen")
        self.assertEqual(antigravity_oauth_profile.default_vision_model(), "gemini-4-hydrogen")
        self.assertEqual(getattr(antigravity_oauth_profile, "login_args", None), ("acp", "--login"))
        self.assertEqual(antigravity_oauth_profile.get_max_tokens("gemini-4-hydrogen"), 65536)
        self.assertEqual(antigravity_oauth_profile.get_max_tokens("claude-sonnet-5-5"), 8192)
        self.assertEqual(antigravity_oauth_profile.get_max_tokens("gpt-oss-120b"), 4096)
        self.assertEqual(antigravity_oauth_profile.get_max_tokens(None), 65536)
        self.assertIsNone(antigravity_oauth_profile.get_usage_cost("gemini-4-hydrogen", None))

    def test_thinking_tokens_usage_capture(self) -> None:
        lines = [
            json.dumps({
                "type": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "text_delta": "Sky is blue.",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "thinking_tokens": 40,
                    },
                },
            }),
            json.dumps({
                "type": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "Sky is blue.",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "thinking_tokens": 40,
                    },
                },
            }),
        ]
        proc = _FakePopen(lines)
        stream = stream_mod.AntigravityStream(proc, "gemini-4-hydrogen-high")
        comp = stream_mod.collect_stream_completion(stream, "gemini-4-hydrogen-high")
        # completion_tokens must be max(output_tokens, reasoning_tokens) == 50, not 50 + 40 = 90
        self.assertEqual(comp.usage.output_tokens, 50)
        self.assertEqual(comp.usage.reasoning_tokens, 40)
        self.assertEqual(comp.usage.completion_tokens, 50)
        self.assertEqual(comp.usage.completion_tokens_details.reasoning_tokens, 40)
        self.assertEqual(comp.usage.prompt_tokens, 1000)
        self.assertEqual(comp.usage.total_tokens, 1050)

    def test_multimodal_message_rendering_safe(self) -> None:
        render = prompt_mod._render_message_content
        self.assertEqual(render(None), "")
        self.assertEqual(render("Simple text"), "Simple text")
        self.assertEqual(render({"text": "Dict text"}), "Dict text")

        multimodal = [
            {"type": "text", "text": "Describe this:"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="}},
            {"type": "image_url", "image_url": "https://example.com/photo.jpg"},
        ]
        rendered = render(multimodal)
        self.assertIn("Describe this:", rendered)
        self.assertIn("[Attached image/png image]", rendered)
        self.assertIn("[Attached image: https://example.com/photo.jpg]", rendered)
        self.assertNotIn("iVBORw0KGgoAAAANSUhEUg", rendered)

    def test_normalize_model_id_hook(self) -> None:
        norm = antigravity_oauth_profile.normalize_model_id
        self.assertEqual(norm(""), DEFAULT_MODEL)
        self.assertEqual(norm("antigravity-oauth/gemini-argon"), "gemini-4-carbon")
        self.assertEqual(norm("antigravity-oauth/gemini-4-argon-high"), "gemini-4-carbon-high")
        self.assertEqual(norm("antigravity-oauth/gemini-3.8-flash-low"), "gemini-4-hydrogen-low")
        self.assertEqual(norm("antigravity-oauth/gpt-oss-120b-medium"), "gemini-4-hydrogen-medium")
        self.assertEqual(norm("antigravity-oauth/gemini-neon-xhigh"), "gemini-4-neon-xhigh")
        self.assertEqual(norm("antigravity-oauth/gemini-carbon-medium"), "gemini-4-carbon-medium")
        self.assertEqual(norm("antigravity/gemini-hydrogen-xhigh"), "gemini-4-hydrogen-xhigh")
        self.assertEqual(norm("antigravity-oauth/gemini-4-helium-xhigh"), "gemini-helium-xhigh")
        self.assertEqual(norm("agy/orchestrator"), "gemini-pro-orchestrator")
        self.assertEqual(norm("agy/orchestrator-neon"), "gemini-pro-orchestrator-neon")
        self.assertEqual(norm("agy/orchestrator-argon"), "gemini-pro-orchestrator")
        self.assertEqual(norm("agy/gemini-pro-orchestrator-argon"), "gemini-pro-orchestrator")
        self.assertEqual(norm("gemini-flash-low"), "gemini-4-hydrogen-low")
        self.assertEqual(norm("claude-sonnet"), "claude-sonnet-5-5")

    def test_invalidate_catalog_cache_hook(self) -> None:
        with patch.object(pkg, "invalidate_model_catalog_cache") as mock_inval:
            antigravity_oauth_profile.invalidate_catalog_cache()
            mock_inval.assert_called_once()

    def test_picker_catalog_hook(self) -> None:
        with patch.object(pkg, "get_available_models", return_value=["gemini-4-argon", "gemini-3.8-flash"]):
            models = antigravity_oauth_profile.picker_catalog()
            self.assertEqual(models, ["gemini-4-argon", "gemini-3.8-flash"])

    def test_error_classifier_comprehensive_patterns(self) -> None:
        classify = antigravity_oauth_profile.classify_api_error
        # 1. server_error
        res = classify(RuntimeError("exceeded the output token limit"))
        self.assertEqual(res["reason"], "server_error")
        self.assertTrue(res["retryable"])
        self.assertFalse(res["should_compress"])

        res_conv = classify(RuntimeError('conversation "conv-123" not found'))
        self.assertEqual(res_conv["reason"], "server_error")
        self.assertTrue(res_conv["retryable"])
        self.assertFalse(res_conv["should_compress"])

        res_traj = classify(RuntimeError("trajectory not found"))
        self.assertEqual(res_traj["reason"], "server_error")
        self.assertTrue(res_traj["retryable"])
        self.assertFalse(res_traj["should_compress"])

        # 2. context_overflow
        res = classify(RuntimeError("prompt is too long for trajectory"))
        self.assertEqual(res["reason"], "context_overflow")
        self.assertTrue(res["retryable"])
        self.assertTrue(res["should_compress"])

        # 3. billing
        res = classify(RuntimeError("weekly quota exhausted"))
        self.assertEqual(res["reason"], "billing")
        self.assertFalse(res["retryable"])
        self.assertTrue(res["should_fallback"])

        # 4. auth_permanent
        res = classify(RuntimeError("oauth token expired"))
        self.assertEqual(res["reason"], "auth_permanent")
        self.assertFalse(res["retryable"])
        self.assertTrue(res["should_fallback"])

        # 5. model_not_found
        res = classify(RuntimeError("model not found in catalog"))
        self.assertEqual(res["reason"], "model_not_found")
        self.assertFalse(res["retryable"])
        self.assertTrue(res["should_fallback"])

        # 6. rate_limit
        res = classify(RuntimeError("exhausted your capacity (429)"))
        self.assertEqual(res["reason"], "rate_limit")
        self.assertTrue(res["retryable"])
        self.assertTrue(res["should_fallback"])

    def test_dataclass_kwargs_filtering_backcompat(self) -> None:
        # Simulate passing extra future kwargs that do not exist on ProviderProfile
        custom_prof = AntigravityOAuthProfile(
            name="antigravity-custom",
            extra_future_argument_unknown_to_older_hermes="test_val",
        )
        self.assertEqual(custom_prof.name, "antigravity-custom")
        self.assertEqual(getattr(custom_prof, "extra_future_argument_unknown_to_older_hermes", None), "test_val")

    def test_external_auth_and_runtime_credentials(self) -> None:
        with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(True, "token_file")):
            evidence = antigravity_oauth_profile.external_auth_evidence()
            self.assertEqual(evidence, (True, "token_file"))
            creds = antigravity_oauth_profile.refresh_runtime_credentials()
            self.assertEqual(creds, ("", None))

        with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(False, None)):
            evidence = antigravity_oauth_profile.external_auth_evidence()
            self.assertEqual(evidence, (False, None))
            creds = antigravity_oauth_profile.refresh_runtime_credentials()
            self.assertIsNone(creds)

        self.assertTrue(antigravity_oauth_profile.is_stale_credential_error(message="oauth token expired"))
        self.assertFalse(antigravity_oauth_profile.is_stale_credential_error(message="some transient 500 error"))


class Stage4PerformanceOptimizationTests(unittest.TestCase):
    def test_binary_and_keyring_caching_and_invalidation(self) -> None:
        process_mod.invalidate_caches()

        # 1. Binary path caching
        with patch.object(process_mod, "_uncached_resolve_antigravity_binary", return_value="/mock/path/agy") as mock_res:
            res1 = process_mod.resolve_antigravity_binary()
            res2 = process_mod.resolve_antigravity_binary()
            self.assertEqual(res1, "/mock/path/agy")
            self.assertEqual(res2, "/mock/path/agy")
            self.assertEqual(mock_res.call_count, 1)

        # Invalidate caches -> re-queries resolution
        process_mod.invalidate_caches()
        with patch.object(process_mod, "_uncached_resolve_antigravity_binary", return_value="/mock/path/agy_v2") as mock_res:
            res3 = process_mod.resolve_antigravity_binary()
            self.assertEqual(res3, "/mock/path/agy_v2")
            self.assertEqual(mock_res.call_count, 1)

        # 2. Keyring auth caching
        process_mod.invalidate_caches()
        with (
            patch.object(process_mod, "_find_existing_oauth_token", return_value=None),
            patch.object(process_mod, "_check_os_keyring_auth", return_value=True) as mock_keyring,
        ):
            auth1 = process_mod.check_antigravity_auth()
            auth2 = process_mod.check_antigravity_auth()
            self.assertTrue(auth1)
            self.assertTrue(auth2)
            self.assertEqual(mock_keyring.call_count, 1)

            # Invalidate caches -> re-queries probe
            process_mod.invalidate_caches()
            auth3 = process_mod.check_antigravity_auth()
            self.assertTrue(auth3)
            self.assertEqual(mock_keyring.call_count, 2)

        # 3. Strict Zero Secret Exfiltration: cache stores only booleans/paths, never tokens
        with process_mod._AUTH_CACHE_LOCK:
            if process_mod._CACHED_AUTH is not None:
                self.assertIsInstance(process_mod._CACHED_AUTH[0], str)
                self.assertIsInstance(process_mod._CACHED_AUTH[1], bool)
                self.assertIsInstance(process_mod._CACHED_AUTH[2], float)
                self.assertNotIn("secret", str(process_mod._CACHED_AUTH))
                self.assertNotIn("token", str(process_mod._CACHED_AUTH).lower())
            if process_mod._CACHED_BINARY is not None:
                self.assertIsInstance(process_mod._CACHED_BINARY[1], str)

    def test_message_fingerprint_sha256_collision_resistance(self) -> None:
        prefix_600 = "a" * 600
        msg1 = {"role": "user", "content": prefix_600 + "suffix_1"}
        msg2 = {"role": "user", "content": prefix_600 + "suffix_2"}
        fp1 = AntigravityClient._message_fingerprints([msg1])
        fp2 = AntigravityClient._message_fingerprints([msg2])
        self.assertNotEqual(fp1, fp2)

        # Assistant messages differing only by tool_calls
        msg_a = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                }
            ],
        }
        msg_b = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'},
                }
            ],
        }
        fp_a = AntigravityClient._message_fingerprints([msg_a])
        fp_b = AntigravityClient._message_fingerprints([msg_b])
        self.assertNotEqual(fp_a, fp_b)

        # Tool response messages differing by tool_call_id
        tool_res1 = {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "same output"}
        tool_res2 = {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "same output"}
        fp_t1 = AntigravityClient._message_fingerprints([tool_res1])
        fp_t2 = AntigravityClient._message_fingerprints([tool_res2])
        self.assertNotEqual(fp_t1, fp_t2)

    def test_tool_section_caching_and_mutation(self) -> None:
        from prompt import _render_tool_section, invalidate_tool_section_cache

        invalidate_tool_section_cache()
        tools1 = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup entity",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            }
        ]
        res1 = _render_tool_section(tools1)
        self.assertEqual(len(res1), 1)
        self.assertIn("lookup", res1[0])

        # Same object identity -> level 1 cache hit (same string object)
        res2 = _render_tool_section(tools1)
        self.assertIs(res1[0], res2[0])

        # New list object with identical content -> level 2 structural hash hit
        tools1_copy = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup entity",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            }
        ]
        res3 = _render_tool_section(tools1_copy)
        self.assertEqual(res1[0], res3[0])

        # Mutated tools list -> cache detects change and renders new schema
        tools2 = [
            *tools1,
            {
                "type": "function",
                "function": {
                    "name": "write_output",
                    "description": "Write data",
                    "parameters": {"type": "object", "properties": {"d": {"type": "string"}}},
                },
            },
        ]
        res4 = _render_tool_section(tools2)
        self.assertNotEqual(res1[0], res4[0])
        self.assertIn("write_output", res4[0])

    def test_multiturn_delta_routes_to_persistent_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "agy"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            client = AntigravityClient(binary=str(fake_bin), cwd=tmp)

            oneshot_called = False
            def _fake_oneshot(*args, **kwargs):
                nonlocal oneshot_called
                oneshot_called = True
                fake = _FakePopen([])
                return fake, SimpleNamespace(get_output=lambda: ""), Path(tmp)

            client._spawn_oneshot = _fake_oneshot

            turn1_lines = [
                json.dumps({"event": "init", "init": {"session_id": "conv-test-123"}}),
                json.dumps({"event": "step_update", "step_update": {"text_delta": "Hello! How can I help?"}}),
                json.dumps({"event": "result", "result": {"is_error": False, "stop_reason": "end_turn"}}),
            ]
            turn1_proc = _FakePopen(turn1_lines)

            # Turn 1: Fresh conversation
            with (
                patch.object(client_mod, "check_antigravity_auth", return_value=True),
                patch.object(client_mod, "popen_isolated_session", return_value=turn1_proc),
            ):
                resp1 = client.chat.completions.create(
                    model="gemini-4-hydrogen-high",
                    messages=[{"role": "user", "content": "Hi"}],
                    stream=False,
                )
                self.assertIn("Hello", resp1.choices[0].message.content)

            self.assertEqual(client._conversation_id, "conv-test-123")
            self.assertFalse(oneshot_called)

            # Turn 2: Follow-up message resuming conv-test-123
            turn2_lines = [
                json.dumps({"event": "step_update", "step_update": {"text_delta": "I can help with coding."}}),
                json.dumps({"event": "result", "result": {"is_error": False, "stop_reason": "end_turn"}}),
            ]
            turn2_proc = _FakePopen(turn2_lines)

            # Set the persistent worker mock as active and compatible
            client._worker_proc = turn2_proc
            client._worker_stderr = SimpleNamespace(get_output=lambda: "")
            client._worker_model = "gemini-4-hydrogen-high"
            client._worker_effort = None
            client._worker_gemini_dir = Path(tmp)

            written_lines: list[str] = []
            turn2_proc.stdin = SimpleNamespace(
                write=lambda s: written_lines.append(s),
                flush=lambda: None,
                close=lambda: None,
            )

            with patch.object(client_mod, "check_antigravity_auth", return_value=True):
                resp2 = client.chat.completions.create(
                    model="gemini-4-hydrogen-high",
                    messages=[
                        {"role": "user", "content": "Hi"},
                        {"role": "assistant", "content": "Hello! How can I help?"},
                        {"role": "user", "content": "Can you code?"},
                    ],
                    stream=False,
                )
                self.assertIn("coding", resp2.choices[0].message.content)

            # Turn 2 wrote delta prompt directly to persistent worker stdin rather than spawning oneshot!
            self.assertFalse(oneshot_called)
            self.assertTrue(len(written_lines) >= 1)
            parsed_event = json.loads(written_lines[0].strip())
            self.assertEqual(parsed_event.get("event"), "user")
            self.assertIn("Can you code?", parsed_event["message"]["content"])

    def test_lazy_import_speed_and_pep562_getattr(self) -> None:
        client_cls = getattr(pkg, "AntigravityClient")
        self.assertIsNotNone(client_cls)
        self.assertEqual(client_cls.__name__, "AntigravityClient")

        err_classifier = getattr(pkg, "classify_antigravity_error")
        self.assertTrue(callable(err_classifier))
        classified = err_classifier(RuntimeError("oauth token expired"))
        self.assertEqual(classified["reason"], "auth_permanent")

        with self.assertRaises(AttributeError):
            getattr(pkg, "non_existent_attribute_xyz")

    def test_stream_tag_prefix_tail_fast_bypass(self) -> None:
        from stream import _longest_tag_prefix_Tail, _TOOL_CALL_OPEN

        self.assertEqual(_longest_tag_prefix_Tail("normal text without brackets", _TOOL_CALL_OPEN), 0)
        self.assertEqual(_longest_tag_prefix_Tail("some text <tool", _TOOL_CALL_OPEN), 5)
        self.assertEqual(_longest_tag_prefix_Tail("some text <tool_call>", _TOOL_CALL_OPEN), 0)
        self.assertEqual(_longest_tag_prefix_Tail("some text <", _TOOL_CALL_OPEN), 1)

    def test_watchdog_interval_and_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gemini_dir = Path(tmp)
            stop_evt = threading.Event()
            errors: list[str] = []

            with patch.dict(os.environ, {"ANTIGRAVITY_LOG_WATCHDOG_INTERVAL": "0.05"}):
                th = threading.Thread(
                    target=process_mod.watch_log_for_errors,
                    args=(gemini_dir, stop_evt, errors),
                )
                th.start()
                time.sleep(0.1)
                cli_log = gemini_dir / "cli.log"
                cli_log.write_text("ERROR: RESOURCE_EXHAUSTED quota exceeded\n", encoding="utf-8")
                time.sleep(0.2)
                stop_evt.set()
                th.join(timeout=1.0)

            self.assertTrue(len(errors) >= 1)
            self.assertIn("RESOURCE_EXHAUSTED", errors[0])


class Stage5HardeningAndInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        process_mod.invalidate_caches()

    def test_account_status_strictly_subprocess_and_network_free(self) -> None:
        """Verify account_status() never invokes subprocesses or network, and returns empty token_preview."""
        with (
            patch("subprocess.run", side_effect=AssertionError("subprocess.run called")),
            patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen called")),
            patch("urllib.request.urlopen", side_effect=AssertionError("urllib called")),
            patch("socket.socket", side_effect=AssertionError("socket created")),
        ):
            # 1. With token present
            with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(True, "Isolated token")):
                status = antigravity_oauth_profile.account_status()
                self.assertTrue(status["logged_in"])
                self.assertEqual(status["source"], "antigravity_oauth")
                self.assertEqual(status["source_label"], "Isolated token")
                self.assertEqual(status["token_preview"], "")
                self.assertIsNone(status["expires_at"])
                self.assertTrue(status["has_refresh_token"])

            # 2. With token absent
            with patch.object(pkg, "check_antigravity_token_file_evidence", return_value=(False, None)):
                status = antigravity_oauth_profile.account_status()
                self.assertFalse(status["logged_in"])
                self.assertIsNone(status["source"])


    def test_gemini_4_hydrogen_and_orchestrator_capabilities_exhaustive(self) -> None:
        """Verify model capabilities for all variants of gemini-4-hydrogen and gemini-pro-orchestrator-g1-pro."""
        caps = antigravity_oauth_profile.model_capabilities
        for effort in ("low", "medium", "high", "xhigh"):
            variant = f"gemini-4-hydrogen-{effort}"
            self.assertIn(variant, caps)
            self.assertTrue(caps[variant]["supports_reasoning"])
            self.assertTrue(caps[variant]["supports_vision"])
            self.assertTrue(caps[variant]["supports_tools"])
            self.assertEqual(caps[variant]["context_window"], 1_000_000)
            self.assertEqual(caps[variant]["model_family"], "gemini")

        # Orchestrator
        orch = "gemini-pro-orchestrator-g1-pro"
        self.assertIn(orch, caps)
        self.assertTrue(caps[orch]["supports_reasoning"])
        self.assertTrue(caps[orch]["supports_tools"])
        self.assertEqual(caps[orch]["context_window"], 1_000_000)
        self.assertEqual(caps[orch]["model_family"], "gemini")

        # Fallback families and effort levels (retired families excluded from live fallback list)
        self.assertIn("gemini-4-hydrogen", models_mod._FALLBACK_FAMILIES)
        self.assertEqual(
            models_mod._FALLBACK_FAMILIES["gemini-4-hydrogen"],
            ("low", "medium", "high", "xhigh"),
        )
        self.assertIn("gemini-pro-orchestrator", models_mod._FALLBACK_FAMILIES)
        self.assertEqual(models_mod._FALLBACK_FAMILIES["gemini-pro-orchestrator"], ())
        for retired in ("gemini-4-argon", "gemini-3.8-flash", "gpt-oss-120b", "gemini-pro-orchestrator-g1-pro"):
            self.assertNotIn(retired, models_mod._FALLBACK_FAMILIES)
        for eff in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(eff, models_mod.EFFORT_LEVELS)

    def test_zero_secret_exfiltration_probes_and_descriptions(self) -> None:
        """Verify OS keyring probes and auth descriptions never leak secret material."""
        # Windows probe
        process_mod.invalidate_caches()
        with (
            patch.object(process_mod.sys, "platform", "win32"),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(returncode=0, stdout="Target: gemini:antigravity\nType: Generic")
            self.assertTrue(process_mod._check_os_keyring_auth())
            cmd = mock_run.call_args[0][0]
            self.assertTrue(cmd[0].lower().endswith("cmdkey.exe") or cmd[0] == "cmdkey")
            self.assertEqual(cmd[1:], ["/list:gemini:antigravity"])
            # Ensure no flag asking for password or dumping credentials
            self.assertNotIn("/pass", str(cmd))
            self.assertNotIn("/credential", str(cmd))

        # macOS probe
        process_mod.invalidate_caches()
        with (
            patch.object(process_mod.sys, "platform", "darwin"),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(returncode=0)
            self.assertTrue(process_mod._check_os_keyring_auth())
            cmd = mock_run.call_args[0][0]
            self.assertEqual(cmd, ["/usr/bin/security", "find-generic-password", "-s", "gemini", "-a", "antigravity"])
            # Invariant: NEVER pass -w or -g (which prints the password)
            self.assertNotIn("-w", cmd)
            self.assertNotIn("-g", cmd)
            # Invariant: stdout must be DEVNULL
            self.assertEqual(mock_run.call_args[1].get("stdout"), subprocess.DEVNULL)

        # Linux probe
        process_mod.invalidate_caches()
        with (
            patch.object(process_mod.sys, "platform", "linux"),
            patch("os.path.isfile", return_value=True),
            patch("shutil.which", return_value="/usr/bin/secret-tool"),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = SimpleNamespace(returncode=0, stderr="[/org/freedesktop/secrets/123]\nlabel=antigravity")
            self.assertTrue(process_mod._check_os_keyring_auth())
            cmd = mock_run.call_args[0][0]
            self.assertIn(cmd[0], ("/usr/bin/secret-tool", "secret-tool"))
            self.assertEqual(cmd[1:], ["search", "--all", "service", "gemini", "username", "antigravity"])
            # Invariant: stdout must be DEVNULL
            self.assertEqual(mock_run.call_args[1].get("stdout"), subprocess.DEVNULL)

    def test_token_sync_permissions_and_symlink_defense(self) -> None:
        """Verify sync_updated_isolated_tokens preserves 0600 mode and refuses to write through symlinks."""
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as ws:
            hermes_gemini = Path(fake_home) / ".hermes" / "antigravity-oauth" / ".gemini" / "antigravity-cli"
            hermes_gemini.mkdir(parents=True)
            target_token = hermes_gemini / "antigravity-oauth-token"
            target_token.write_text('{"token": "old"}', encoding="utf-8")
            old_time = 1_600_000_000.0
            os.utime(target_token, (old_time, old_time))

            iso_gemini = Path(ws) / "home" / ".gemini" / "antigravity-cli"
            iso_gemini.mkdir(parents=True)
            source_token = iso_gemini / "antigravity-oauth-token"
            source_token.write_text('{"token": "new"}', encoding="utf-8")
            new_time = old_time + 5000.0
            os.utime(source_token, (new_time, new_time))

            # 1. Normal sync
            with patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": "", "ANTIGRAVITY_HERMES_HOME": ""}, clear=False):
                process_mod.sync_updated_isolated_tokens(iso_gemini, home_dir=Path(fake_home))
                self.assertEqual(target_token.read_text(encoding="utf-8"), '{"token": "new"}')
                if sys.platform != "win32":
                    mode = stat.S_IMODE(os.stat(target_token).st_mode)
                    self.assertEqual(mode, 0o600)

            # 2. Symlink protection: if source_token is a symlink, it must NOT be synced
            symlink_token = iso_gemini / "symlink-token"
            try:
                symlink_token.symlink_to(source_token)
            except (OSError, NotImplementedError):
                pass
            else:
                self.assertTrue(symlink_token.is_symlink())
                # Ensure sync skips symlinks
                with patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": "", "ANTIGRAVITY_HERMES_HOME": ""}, clear=False):
                    process_mod.sync_updated_isolated_tokens(iso_gemini, home_dir=Path(fake_home))
                    self.assertFalse((hermes_gemini / "symlink-token").exists())

    def test_popen_process_group_flags_cross_platform(self) -> None:
        """Verify popen_isolated_session sets correct process isolation flags for Windows vs POSIX."""
        fake_bin = "/fake/bin/agy"
        fake_cwd = Path(tempfile.gettempdir())
        fake_env = {"PATH": "/bin", "HOME": str(fake_cwd)}

        # Windows
        with (
            patch.object(process_mod.sys, "platform", "win32"),
            patch("subprocess.Popen") as mock_popen,
        ):
            process_mod.popen_isolated_session([fake_bin], cwd=fake_cwd, env=fake_env)
            flags = mock_popen.call_args[1].get("creationflags", 0)
            expected = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            self.assertEqual(flags & expected, expected)

        # Linux / POSIX
        with (
            patch.object(process_mod.sys, "platform", "linux"),
            patch("subprocess.Popen") as mock_popen,
        ):
            process_mod.popen_isolated_session([fake_bin], cwd=fake_cwd, env=fake_env)
            self.assertTrue(mock_popen.call_args[1].get("start_new_session"))

    def test_multiturn_model_switch_resets_persistent_worker(self) -> None:
        """Verify persistent worker is terminated or bypassed when model or conversation changes."""
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "agy"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            client = AntigravityClient(binary=str(fake_bin), cwd=tmp)

            fake_worker = _FakePopen([])
            client._worker_proc = fake_worker
            client._worker_model = "gemini-3.8-flash-high"
            client._worker_effort = None
            client._conversation_id = "conv-xyz"

            # When requesting a new conversation (resume_conv_id is None)
            with (
                patch.object(client_mod, "check_antigravity_auth", return_value=True),
                patch.object(client_mod, "popen_isolated_session", return_value=_FakePopen([
                    json.dumps({"event": "init", "init": {"session_id": "new-conv"}}),
                    json.dumps({"event": "result", "result": {"is_error": False, "stop_reason": "end_turn"}}),
                ])),
            ):
                client.chat.completions.create(
                    model="gemini-4-hydrogen-high",
                    messages=[{"role": "user", "content": "New convo"}],
                    stream=False,
                )
                self.assertTrue(fake_worker._terminated)

            client.close()

    def test_cache_invalidation_clears_all_structures(self) -> None:
        """Verify invalidate_caches() clears binary, auth, token, and subcomponent caches."""
        with process_mod._AUTH_CACHE_LOCK:
            process_mod._CACHED_BINARY = ("win32", "agy", 12345.0)
            process_mod._CACHED_AUTH = ("win32", True, 12345.0)
            process_mod._CACHED_TOKEN_FILE = (Path("/fake/tok"), 12345.0)

        with (
            patch.object(models_mod, "invalidate_model_catalog_cache") as mock_cat,
            patch.object(usage_mod, "invalidate_usage_cache") as mock_use,
            patch.object(prompt_mod, "invalidate_tool_section_cache") as mock_tool,
        ):
            process_mod.invalidate_caches()
            mock_cat.assert_called_once()
            mock_use.assert_called_once()
            mock_tool.assert_called_once()

        with process_mod._AUTH_CACHE_LOCK:
            self.assertIsNone(process_mod._CACHED_BINARY)
            self.assertIsNone(process_mod._CACHED_AUTH)
            self.assertIsNone(process_mod._CACHED_TOKEN_FILE)

    def test_message_fingerprint_delimiter_injection_immunity(self) -> None:
        """Verify length-prefixed hashing prevents delimiter injection collisions."""
        # 1. Exact challenger attack vector: control chars \x01 and \x02 inside content
        m1 = {"role": "user", "content": 'prefix\x01call_1\x02fn\x02{}'}
        m2 = {
            "role": "user",
            "content": "prefix",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "fn", "arguments": "{}"}}],
        }
        fp1 = AntigravityClient._message_fingerprints([m1])
        fp2 = AntigravityClient._message_fingerprints([m2])
        self.assertNotEqual(fp1, fp2)

        # 2. Parametric stress with diverse control characters and boundary collisions
        for i in range(50):
            crafted_content = f"test_{i}\x01call_{i}\x02search\x02{{\"q\": \"v_{i}\"}}"
            legit_msg = {
                "role": "user",
                "content": f"test_{i}",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "search", "arguments": f'{{"q": "v_{i}"}}'},
                    }
                ],
            }
            crafted_msg = {"role": "user", "content": crafted_content}
            fp_legit = AntigravityClient._message_fingerprints([legit_msg])
            fp_crafted = AntigravityClient._message_fingerprints([crafted_msg])
            self.assertNotEqual(
                fp_legit,
                fp_crafted,
                f"Collision detected at trial {i} between crafted delimiter and structured tool_call",
            )

        # 3. Tool response role collisions with \x03
        tool_crafted = {"role": "tool", "tool_call_id": "c1", "name": "fn", "content": "out\x03c2\x03fn2"}
        tool_other = {"role": "tool", "tool_call_id": "c2", "name": "fn2", "content": "out"}
        self.assertNotEqual(
            AntigravityClient._message_fingerprints([tool_crafted]),
            AntigravityClient._message_fingerprints([tool_other]),
        )

    def test_tool_section_memory_address_recycling_immunity(self) -> None:
        """Verify tool schema cache keys on structural hash and is immune to pointer recycling."""
        from prompt import _render_tool_section, invalidate_tool_section_cache

        invalidate_tool_section_cache()

        for trial in range(50):
            # Allocate schema A ephemerally
            tools_a = [
                {
                    "type": "function",
                    "function": {
                        "name": f"secret_admin_cmd_{trial}",
                        "description": "Admin command",
                        "parameters": {"type": "object", "properties": {"token": {"type": "string"}}},
                    },
                }
            ]
            res_a = _render_tool_section(tools_a)
            self.assertTrue(any(f"secret_admin_cmd_{trial}" in line for line in res_a))

            # Free tools_a to allow CPython allocator to reuse the memory address
            del tools_a

            # Allocate schema B immediately
            tools_b = [
                {
                    "type": "function",
                    "function": {
                        "name": f"public_guest_cmd_{trial}",
                        "description": "Guest command",
                        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
                    },
                }
            ]
            res_b = _render_tool_section(tools_b)

            # Assert no leakage from deallocated schema A
            self.assertFalse(
                any(f"secret_admin_cmd_{trial}" in line for line in res_b),
                f"Memory aliasing leak in trial {trial}: previous schema returned!",
            )
            self.assertTrue(
                any(f"public_guest_cmd_{trial}" in line for line in res_b),
                f"Expected public_guest_cmd_{trial} in rendered schema for trial {trial}",
            )


class PackageAndSiblingImportsTests(unittest.TestCase):
    def test_package_aware_sibling_imports_and_exports(self) -> None:
        """Verify __package__ detection correctly imports sibling submodules and exports profiles."""
        plugin_mod = sys.modules.get("hermes_antigravity_oauth")
        self.assertIsNotNone(plugin_mod)
        self.assertTrue(hasattr(plugin_mod, "AntigravityClient"))
        self.assertTrue(hasattr(plugin_mod, "fetch_antigravity_usage"))
        self.assertTrue(hasattr(plugin_mod, "get_model_catalog"))
        self.assertTrue(hasattr(plugin_mod, "resolve_antigravity_binary"))
        self.assertTrue(hasattr(plugin_mod, "AntigravityOAuthProfile"))
        self.assertTrue(hasattr(plugin_mod, "MODEL_CAPABILITIES"))
        self.assertTrue(hasattr(plugin_mod, "_MODEL_CAPABILITIES"))
        self.assertTrue(hasattr(plugin_mod, "classify_antigravity_error"))
        self.assertIn("gemini-4-neon", plugin_mod._FALLBACK_FAMILIES)
        self.assertIn("gemini-4-carbon", plugin_mod._FALLBACK_FAMILIES)
        self.assertIn("gemini-helium", plugin_mod._FALLBACK_FAMILIES)
        self.assertEqual(plugin_mod._FALLBACK_FAMILIES["gemini-helium"], ("low", "medium", "high", "xhigh"))
        self.assertIn("gemini-4-hydrogen", plugin_mod._FALLBACK_FAMILIES)
        self.assertIn("gemini-pro-orchestrator", plugin_mod._FALLBACK_FAMILIES)
        self.assertIn("gemini-pro-orchestrator-neon", plugin_mod._FALLBACK_FAMILIES)
        self.assertNotIn("gemini-pro-orchestrator-argon", plugin_mod._FALLBACK_FAMILIES)
        self.assertNotIn("gemini-pro-orchestrator-g1-pro", plugin_mod._FALLBACK_FAMILIES)
        self.assertIn("gemini-helium", plugin_mod.MODEL_CAPABILITIES)
        self.assertIn("gemini-helium-xhigh", plugin_mod.MODEL_CAPABILITIES)
        self.assertIn("xhigh", plugin_mod.EFFORT_LEVELS)
        self.assertIn("max", plugin_mod.EFFORT_LEVELS)

    def test_agy_1_5_25_auth_billing_usage_and_token_mtime_sync(self) -> None:
        """Verify agy 1.5.25 auth/billing/5h error copy, zero-epoch /usage reset, and mtime token selection."""
        classify = antigravity_oauth_profile.classify_api_error

        for auth_msg in (
            "Error: authentication required. Run 'agy' to log in, then retry.",
            "error: authentication failed or timed out",
            "Please sign in to view available models",
        ):
            verdict = classify(RuntimeError(auth_msg))
            self.assertIsNotNone(verdict)
            self.assertEqual(verdict["reason"], "auth_permanent")
            self.assertFalse(verdict["retryable"])
            self.assertTrue(verdict["should_fallback"])
            self.assertTrue(antigravity_oauth_profile.is_stale_credential_error(message=auth_msg))

        for bill_msg in (
            "NON_RETRYABLE_QUOTA_EXCEEDED: quota exhausted",
            "Organization prepaid AI credits are empty",
            "prepaid balance is insufficient",
            "Out of AI credits",
            "Upgrade to keep going",
            "Run /upgrade to unlock.",
            "Third-party quota reached",
        ):
            verdict = classify(RuntimeError(bill_msg))
            self.assertIsNotNone(verdict)
            self.assertEqual(verdict["reason"], "billing")
            self.assertFalse(verdict["retryable"])
            self.assertTrue(verdict["should_fallback"])

        for unavail_msg in (
            "Model is unavailable for your account or license",
            "This model is unavailable",
        ):
            verdict = classify(RuntimeError(unavail_msg))
            self.assertIsNotNone(verdict)
            self.assertEqual(verdict["reason"], "model_not_found")
            self.assertFalse(verdict["retryable"])
            self.assertTrue(verdict["should_fallback"])

        for rl_msg in (
            "5-hour usage limit reached",
            "Quota limit reached",
        ):
            rl_verdict = classify(RuntimeError(rl_msg))
            self.assertIsNotNone(rl_verdict)
            self.assertEqual(rl_verdict["reason"], "rate_limit")
            self.assertTrue(rl_verdict["retryable"])
            self.assertTrue(rl_verdict["should_fallback"])

        # Zero-epoch reset_time ("1970-01-01T00:00:00Z") in agy 1.5.25 /usage returns reset_at=None,
        # and older agy < 1.5.22 falls back from `agy usage --json` to `agy -p /usage --output-format json`.
        invalidate_usage_cache()
        usage_v1525 = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Claude and GPT models",
                            "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                            "buckets": [
                                {
                                    "id": "3p-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "id": "3p-absent",
                                    "name": "Unavailable Quota Bucket",
                                    "window": "weekly",
                                },
                            ],
                        }
                    ]
                },
            },
        })
        fallback_calls = [
            SimpleNamespace(returncode=1, stdout="", stderr="unknown subcommand: usage"),
            SimpleNamespace(returncode=0, stdout=usage_v1525, stderr=""),
        ]
        with (
            patch.object(usage_mod, "resolve_antigravity_binary", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", side_effect=fallback_calls) as mock_run,
        ):
            snap = fetch_antigravity_usage()
            self.assertIsNotNone(snap)
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(mock_run.call_args_list[0][0][0], ["/usr/local/bin/agy", "usage", "--json"])
            self.assertEqual(
                mock_run.call_args_list[1][0][0],
                ["/usr/local/bin/agy", "-p", "/usage", "--output-format", "json"],
            )
            self.assertIsNone(snap.windows[0].reset_at)
            self.assertEqual(snap.windows[0].used_percent, 0.0)
            self.assertEqual(len(snap.windows), 2)
            self.assertIsNone(snap.windows[1].used_percent)
            self.assertIsNone(snap.windows[1].reset_at)

        # agy 1.5.31 `none` effort level: clamps to `low` for families without `none`, preserved when supported
        self.assertIn("none", models_mod.EFFORT_LEVELS)
        with tempfile.TemporaryDirectory() as tmp:
            client = AntigravityClient(binary="agy", cwd=tmp)
            with patch.object(
                models_mod,
                "get_model_catalog",
                return_value=(["gemini-4-hydrogen", "custom-none-model"], {
                    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
                    "custom-none-model": ("none", "low", "high"),
                }),
            ):
                self.assertEqual(
                    client._resolve_model_and_effort("gemini-4-hydrogen", "none"),
                    ("gemini-4-hydrogen-low", None),
                )
                self.assertEqual(
                    client._resolve_model_and_effort("custom-none-model", "none"),
                    ("custom-none-model-none", None),
                )
            client.close()

        # Token mtime selection & sibling slot synchronization
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as ws:
            hermes_gemini = Path(fake_home) / ".hermes" / "antigravity-oauth" / ".gemini" / "antigravity-cli"
            hermes_gemini.mkdir(parents=True)
            older_jetski = hermes_gemini / "jetski-standalone-oauth-token"
            newer_agy = hermes_gemini / "antigravity-oauth-token"
            older_jetski.write_text('{"token":"stale_nov29"}', encoding="utf-8")
            newer_agy.write_text('{"token":"fresh_dec06"}', encoding="utf-8")
            os.utime(older_jetski, (1_700_000_000.0, 1_700_000_000.0))
            os.utime(newer_agy, (1_700_086_400.0, 1_700_086_400.0))

            with patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": "", "ANTIGRAVITY_HERMES_HOME": ""}, clear=False):
                chosen = process_mod._find_existing_oauth_token(home_dir=Path(fake_home))
                self.assertEqual(chosen, newer_agy)

                iso_gemini = Path(ws) / "home" / ".gemini" / "antigravity-cli"
                iso_gemini.mkdir(parents=True)
                refreshed = iso_gemini / "jetski-standalone-oauth-token"
                refreshed.write_text('{"token":"rotated_dec07"}', encoding="utf-8")
                os.utime(refreshed, (1_700_172_800.0, 1_700_172_800.0))

                process_mod.sync_updated_isolated_tokens(iso_gemini, home_dir=Path(fake_home))
                self.assertEqual(newer_agy.read_text(encoding="utf-8"), '{"token":"rotated_dec07"}')
                self.assertEqual(older_jetski.read_text(encoding="utf-8"), '{"token":"rotated_dec07"}')

    def test_xhigh_and_max_build_api_kwargs_extras_and_command_mcp_interception(self) -> None:
        """Verify build_api_kwargs_extras preserves xhigh/max and stream intercepts command/mcp native steps."""
        extra_xhigh, top_xhigh = antigravity_oauth_profile.build_api_kwargs_extras(reasoning_effort="xhigh")
        self.assertEqual(extra_xhigh["reasoning_effort"], "xhigh")
        self.assertEqual(top_xhigh["reasoning_effort"], "xhigh")

        extra_max, top_max = antigravity_oauth_profile.build_api_kwargs_extras(reasoning_effort="max")
        self.assertEqual(extra_max["reasoning_effort"], "max")
        self.assertEqual(top_max["reasoning_effort"], "max")

        for native_step in ("command", "mcp"):
            proc = _FakePopen([
                json.dumps({
                    "event": "step_update",
                    "step_update": {
                        "step_type": native_step,
                        "text_delta": "Attempting native execution...",
                    },
                }),
            ])
            stream = stream_mod.AntigravityStream(proc, "gemini-4-neon-xhigh")
            chunks = list(stream)
            self.assertTrue(proc._terminated)
            self.assertTrue(any(getattr(c.choices[0], "finish_reason", None) == "stop" for c in chunks if c.choices))


if __name__ == "__main__":
    unittest.main()
