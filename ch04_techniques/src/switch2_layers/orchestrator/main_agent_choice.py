"""主ループのエージェント (Claude Code か Codex) の種類と、ライブモニターの「展示操作」で選ぶモデル・Fast モード。"""

from dataclasses import dataclass
from enum import StrEnum

from switch2_layers.orchestrator.claude_session_command import ORCHESTRATOR_MODEL
from switch2_layers.orchestrator.codex_session_command import DEFAULT_CODEX_MODEL


class AgentKind(StrEnum):
    """run --mode orchestrator と --mode delegate の主ループのエージェント (--agent の値)。"""

    # Claude Code (orchestrator.claude_main_loop_session)
    CLAUDE = "claude"
    # OpenAI Codex の codex app-server (orchestrator.codex_main_loop_session)。モデルは --codex-model で選ぶ
    CODEX = "codex"


AGENT_LABELS: dict[AgentKind, str] = {
    AgentKind.CLAUDE: "Claude Code",
    AgentKind.CODEX: "Codex",
}
# 「展示操作」に並べるモデル。Claude Code には、使えるモデルの一覧を取る方法が無いため、どちらも固定の一覧にする
# (2026-12-17 に、claude 2.1.348 と codex-cli 0.177.3 で、すべてのモデルのセッションを始められることを確かめた)
CLAUDE_MODELS: tuple[str, ...] = (
    ORCHESTRATOR_MODEL,
    "claude-sonnet-5-5",
    "claude-fable-5-2",
    "claude-haiku-5-5",
)
CODEX_MODELS: tuple[str, ...] = (
    DEFAULT_CODEX_MODEL,
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.1-terra",
    "gpt-6-luna",
)


def exhibit_models(codex_model: str) -> dict[AgentKind, tuple[str, ...]]:
    """「展示操作」に並べるモデルを、エージェントごとに返す。Codex は codex_model (--codex-model の値) を先頭に置く。"""
    others = tuple(model for model in CODEX_MODELS if model != codex_model)
    return {
        AgentKind.CLAUDE: CLAUDE_MODELS,
        AgentKind.CODEX: (codex_model, *others),
    }


@dataclass(frozen=True)
class MainAgentChoice:
    """主ループのセッションを始めるエージェントの設定。

    effort   settings.ORCHESTRATOR_EFFORTS のどれか。最初は --orchestrator-effort の値で、「展示操作」で変えられる。
             エージェントとモデルを替えても、値は残す
    fast     Codex の Fast モード。Claude Code では使わない (Codex に戻したときのために値は残す)
    """

    agent: AgentKind
    model: str
    effort: str
    fast: bool = True

    @property
    def label(self) -> str:
        """画面に出す設定 (例: `Codex · gpt-6.2-sol · effort medium · Fast`)。

        セッションの始め方を決める値をすべて含むため、同じなら、セッションを入れ替えなくてよい。
        """
        parts = [AGENT_LABELS[self.agent], self.model, f"effort {self.effort}"]
        if self.agent is AgentKind.CODEX and self.fast:
            parts.append("Fast")
        return " · ".join(parts)
