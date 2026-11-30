"""Non-interactive, read-only Codex CLI adapter for the bounded RCA planner."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


class CodexPlannerModel:
    def __init__(self, host_model):
        self.host_model = host_model
        self.failure = None

    def json_chat(self, messages, **kwargs):
        binary = shutil.which("codex")
        key = os.environ.get("CODEX_API_KEY")
        if not binary or not key:
            self.failure = "codex_cli_missing" if not binary else "codex_credentials_missing"
            return None

        timeout = min(getattr(self.host_model, "call_timeout_s", 120),
                      getattr(self.host_model, "remaining_s", lambda: 120)())
        if timeout <= 0:
            self.failure = "codex_timeout"
            return None
        with tempfile.TemporaryDirectory(prefix="agenticsre-codex-") as workdir:
            answer = Path(workdir) / "result.json"
            cmd = [binary, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                   "--disable", "shell_tool", "-c", 'web_search="disabled"',
                   "--output-schema", str(Path(__file__).with_name("codex_plan_schema.json").resolve()),
                   "--output-last-message", str(answer)]
            base_url = os.environ.get("AGENTICSRE_CODEX_BASE_URL")
            if base_url:
                cmd.extend(["-c", 'model_provider="agenticsre"',
                            "-c", 'model_providers.agenticsre.name="AgenticSRE"',
                            "-c", "model_providers.agenticsre.base_url=" + json.dumps(base_url),
                            "-c", 'model_providers.agenticsre.env_key="CODEX_API_KEY"',
                            "-c", 'model_providers.agenticsre.wire_api="responses"'])
            if model := os.environ.get("AGENTICSRE_CODEX_MODEL"):
                cmd.extend(["--model", model])
            # Never inherit dashboard credentials, user profiles or cluster configuration.
            env = {"HOME": workdir, "CODEX_HOME": workdir, "CODEX_API_KEY": key,
                   "PATH": os.defpath, "LANG": "C.UTF-8"}
            try:
                subprocess.run([*cmd, "-"], input=json.dumps(messages, ensure_ascii=False),
                               text=True, env=env, cwd=workdir, timeout=timeout, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if answer.stat().st_size > 128 * 1024:
                    raise ValueError("oversize plan")
                return json.loads(answer.read_text(encoding="utf-8"))
            except subprocess.TimeoutExpired:
                self.failure = "codex_timeout"
            except (OSError, ValueError, subprocess.CalledProcessError):
                self.failure = "codex_execution_failed"
            return None
