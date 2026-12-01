
import pytest

import agents.hypothesis_agent as module
from agents.hypothesis_agent import HypothesisAgent


class Model:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []

    def json_chat(self, messages, **options):
        self.calls.append((messages, options))
        return next(self.answers)


@pytest.mark.parametrize("runtime", ["python", "openjiuwen"])
def test_initial_candidates_preserve_history_retry_and_host_ids(runtime):
    if runtime == "openjiuwen" and not module.NATIVE_PYTHON.is_file():
        pytest.skip("optional SDK is not installed")
    model = Model([{}, {"hypotheses": [
        {"id": "duplicate", "description": "first", "confidence": 0.2},
        {"id": "duplicate", "description": "second", "confidence": 0.8},
    ]}])
    agent = HypothesisAgent(model)
    agent.runtime = runtime
    candidates = agent.generate("synthetic signal", ["historical marker"])
    assert agent.generation_runtime == runtime
    assert agent.last_generation_method == "llm_with_history"
    assert [(h.id, h.description) for h in candidates] == [("H2", "second"), ("H1", "first")]
    assert len(model.calls) == 2
    assert "historical marker" in model.calls[0][0][1]["content"]
    assert all(options == {"max_tokens": 2048, "thinking": False} for _, options in model.calls)


def test_missing_sdk_distinguishes_auto_explicit_and_rules(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "NATIVE_PYTHON", tmp_path / "absent")
    model = Model([{"hypotheses": [{"description": "check readiness"}]}])
    agent = HypothesisAgent(model)
    agent.runtime = "auto"
    assert agent.generate("synthetic signal")[0].source == "llm"
    assert agent.generation_runtime == "python"
    agent.runtime = "openjiuwen"
    assert agent.generate("synthetic signal")[0].source == "generation_failed"
    assert agent.generation_runtime == "openjiuwen_unavailable"
    assert agent.generate("Pod/target Pending")[0].source == "deterministic_seed"
    assert agent.generation_runtime == "rules"
    assert len(model.calls) == 1


def test_rejected_model_output_cannot_be_reported_as_generated():
    agent = HypothesisAgent(Model([{"hypotheses": [{"description": " "}]}]))
    candidates = agent.generate("synthetic signal")
    assert agent.last_generation_method == "generation_failed"
    assert candidates[0].source == "generation_failed"
