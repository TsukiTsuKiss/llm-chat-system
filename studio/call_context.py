"""Conversation material passed to and returned from interactive calls."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ContextMode = Literal["none", "recent", "all"]


@dataclass(frozen=True)
class CallMessage:
    speaker: str
    text: str


@dataclass
class CallTranscript:
    turns: list[list[CallMessage]] = field(default_factory=list)

    def start_turn(self, text: str) -> None:
        self.turns.append([CallMessage("ユーザー", text)])

    def add(self, speaker: str, text: str) -> None:
        if not self.turns:
            raise RuntimeError("会話のターンがありません")
        self.turns[-1].append(CallMessage(speaker, text))

    def messages(self, mode: ContextMode) -> list[CallMessage]:
        if mode == "none":
            return []
        turns = self.turns[-1:] if mode == "recent" else self.turns
        return [message for turn in turns for message in turn]


def format_call_messages(messages: list[CallMessage]) -> str:
    return "\n\n".join(f"【{message.speaker}】\n{message.text}" for message in messages)


def call_input(topic: str, context: str, *, operation: Literal["call", "jump"] = "call") -> str:
    if not context:
        return topic
    source = "呼び出し元" if operation == "call" else "移動元"
    return f"【{source}から渡された会話】\n{context}\n\n【今回の質問】\n{topic}"


def returned_input(topic: str, results: list[str]) -> str:
    if not results:
        return topic
    return f"【呼び出し先から戻った会話】\n" + "\n\n".join(results) + f"\n\n【今回の質問】\n{topic}"
