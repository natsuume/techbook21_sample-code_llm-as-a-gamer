from dataclasses import replace

from switch2_layers.orchestrator.main_agent_choice import (
    CLAUDE_MODELS,
    CODEX_MODELS,
    AgentKind,
    MainAgentChoice,
    exhibit_models,
)

CODEX = MainAgentChoice(AgentKind.CODEX, "gpt-6.2-sol", "medium")


def test_label_has_every_value_that_needs_a_new_session():
    assert CODEX.label == "Codex · gpt-6.2-sol · effort medium · Fast"
    assert replace(CODEX, fast=False).label == "Codex · gpt-6.2-sol · effort medium"
    claude = MainAgentChoice(AgentKind.CLAUDE, "claude-opus-5-5", "high")
    assert claude.label == "Claude Code · claude-opus-5-5 · effort high"
    # Claude Code では使わない fast の違いで、セッションを入れ替えない
    assert replace(claude, fast=False).label == claude.label


def test_exhibit_models_start_with_the_codex_model_of_the_run():
    assert exhibit_models(CODEX_MODELS[0]) == {
        AgentKind.CLAUDE: CLAUDE_MODELS,
        AgentKind.CODEX: CODEX_MODELS,
    }
    assert exhibit_models("custom")[AgentKind.CODEX] == ("custom", *CODEX_MODELS)
    reordered = exhibit_models(CODEX_MODELS[1])[AgentKind.CODEX]
    assert reordered[0] == CODEX_MODELS[1] and sorted(reordered) == sorted(CODEX_MODELS)
