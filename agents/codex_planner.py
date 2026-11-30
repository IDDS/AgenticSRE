"""Non-interactive, read-only Codex CLI adapter for the bounded RCA planner."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit


def effective_provider(preference):
    if preference == "deployment":
        return os.environ.get("AGENTICSRE_CODEX_PROVIDER", "dedicated").strip().lower()
    return preference


def _connection(provider, platform_key, platform_url, platform_model):
    if provider == "platform":
        key, base_url, model = platform_key, str(platform_url or ""), platform_model
        if not (isinstance(key, str) and key.strip() and base_url and model):
            raise ValueError("codex_platform_config_missing")
    elif provider == "dedicated":
        key = os.environ.get("CODEX_API_KEY")
        base_url = os.environ.get("AGENTICSRE_CODEX_BASE_URL")
        model = os.environ.get("AGENTICSRE_CODEX_MODEL")
        if not key:
            raise ValueError("codex_credentials_missing")
    else:
        raise ValueError("codex_provider_invalid")
    if base_url:
        try:
            url = urlsplit(base_url)
            if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or url.port == 0 or url.query or url.fragment):
                raise ValueError("invalid endpoint")
        except ValueError:
            raise ValueError("codex_endpoint_invalid") from None
    return key, base_url, model


def planner_status(llm_config):
    provider = effective_provider(getattr(llm_config, "codex_provider", "deployment"))
    status = {"provider": provider if provider in ("dedicated", "platform") else "unknown"}
    if not shutil.which("codex"):
        return {**status, "error": "codex_cli_missing"}
    try:
        _connection(provider, llm_config.api_key, llm_config.base_url, llm_config.model)
    except ValueError as exc:
        return {**status, "error": str(exc)}
    return status


def _cli_failure(events: bytes) -> str:
    """Only classify the terminal CLI error, never persist supplier or model text."""
    for line in reversed(events[-131072:].splitlines()):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.failed":
            continue
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str):
            break
        # The status precedes any provider response body. Ignore numbers in that body.
        status = re.match(
            r"^(?:stream disconnected before completion:\s*)?"
            r"(?:unexpected status(?: code)?|HTTP(?: status)?|exceeded retry limit, last status)"
            r"[:\s]+([45]\d{2})\b", message.strip(), re.IGNORECASE,
        )
        if status:
            code = int(status[1])
            if 500 <= code < 600:
                return "codex_provider_unavailable"
            return {
                401: "codex_authentication_failed",
                402: "codex_payment_required",
                403: "codex_access_denied",
                429: "codex_rate_limited",
            }.get(code, "codex_execution_failed")
        break
    return "codex_execution_failed"


class CodexPlannerModel:
    def __init__(self, host_model):
        self.host_model = host_model
        self.failure = None
        self.provider = effective_provider(getattr(host_model, "codex_provider", "deployment"))

    def json_chat(self, messages, **kwargs):
        binary = shutil.which("codex")
        if not binary:
            self.failure = "codex_cli_missing"
            return None
        client = getattr(self.host_model, "client", None)
        try:
            key, base_url, model = _connection(self.provider, getattr(client, "api_key", None),
                                               getattr(client, "base_url", None), getattr(self.host_model, "model", None))
        except ValueError as exc:
            self.failure = str(exc)
            return None

        timeout = min(getattr(self.host_model, "call_timeout_s", 120),
                      getattr(self.host_model, "remaining_s", lambda: 120)())
        if timeout <= 0:
            self.failure = "codex_timeout"
            return None
        with tempfile.TemporaryDirectory(prefix="agenticsre-codex-") as workdir:
            answer = Path(workdir) / "result.json"
            cmd = [binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                   "--disable", "shell_tool", "-c", 'web_search="disabled"',
                   "--output-schema", str(Path(__file__).with_name("codex_plan_schema.json").resolve()),
                   "--output-last-message", str(answer)]
            if base_url:
                cmd.extend(["-c", 'model_provider="agenticsre"',
                            "-c", 'model_providers.agenticsre.name="AgenticSRE"',
                            "-c", "model_providers.agenticsre.base_url=" + json.dumps(base_url),
                            "-c", 'model_providers.agenticsre.env_key="CODEX_API_KEY"',
                            "-c", 'model_providers.agenticsre.wire_api="responses"'])
            if model:
                cmd.extend(["--model", model])
            # Pass only the credential selected for this endpoint.
            env = {"HOME": workdir, "CODEX_HOME": workdir, "CODEX_API_KEY": key,
                   "PATH": os.defpath, "LANG": "C.UTF-8"}
            try:
                result = subprocess.run(
                    [*cmd, "-"], input=json.dumps(messages, ensure_ascii=False).encode("utf-8"),
                    env=env, cwd=workdir, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                if result.returncode:
                    self.failure = _cli_failure(result.stdout)
                    return None
                if answer.stat().st_size > 128 * 1024:
                    raise ValueError("oversize plan")
                return json.loads(answer.read_text(encoding="utf-8"))
            except subprocess.TimeoutExpired:
                self.failure = "codex_timeout"
            except (OSError, ValueError):
                self.failure = "codex_execution_failed"
            return None
