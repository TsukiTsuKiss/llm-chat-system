"""設定駆動のクライアント生成（studio/assistants.py の build_llm / build_chain）のテスト。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest
from langchain_core.messages import SystemMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, ConfigDict

from studio import assistant_availability, assistants
from studio.history import ConversationHistory

REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeGateway(BaseModel):
    """ChatOpperAI に似たクライアント: model_name / instructions を持ち、temperature は無く、知らない引数は黙って無視する。"""

    model_config = ConfigDict(extra="ignore")
    model_name: str = "default-model"
    instructions: str = "default instructions"
    api_key: str | None = None


class FakeOpenAILike(BaseModel):
    model: str = ""
    temperature: float | None = None
    base_url: str | None = None
    api_key: str | None = None
    max_retries: int | None = None
    extra_body: dict | None = None


@pytest.fixture(autouse=True)
def fake_module(monkeypatch):
    module = types.ModuleType("fake_llm_module")
    module.FakeGateway = FakeGateway
    module.FakeOpenAILike = FakeOpenAILike
    monkeypatch.setitem(sys.modules, "fake_llm_module", module)


GATEWAY_CFG = {
    "module": "fake_llm_module", "class": "FakeGateway", "model_param": "model_name", "system_param": "instructions",
}
OPENAI_LIKE_CFG = {"module": "fake_llm_module", "class": "FakeOpenAILike"}


def test_model_and_system_param_come_from_config_and_unsupported_temperature_is_not_sent():
    llm = assistants.build_llm(GATEWAY_CFG, "vendor/model-x", 0.5, system_prompt="SYS")
    assert llm.model_name == "vendor/model-x" and llm.instructions == "SYS"
    assert assistants.supports_temperature(GATEWAY_CFG) is False
    assert assistants._reported_temperature(GATEWAY_CFG, 0.5) is None


def test_without_model_param_the_default_model_argument_is_used():
    llm = assistants.build_llm(OPENAI_LIKE_CFG, "m1", 0.2, system_prompt="ignored")
    assert llm.model == "m1" and llm.temperature == 0.2
    assert assistants._reported_temperature(OPENAI_LIKE_CFG, 0.2) == 0.2


def test_base_url_and_api_key_env_are_read_from_config(monkeypatch):
    cfg = {**OPENAI_LIKE_CFG, "base_url": "https://api.example.test/v1", "api_key_env": "FAKE_TEST_KEY"}
    monkeypatch.delenv("FAKE_TEST_KEY", raising=False)
    with pytest.raises(RuntimeError, match="FAKE_TEST_KEY"):
        assistants.build_llm(cfg, "m", None)

    monkeypatch.setenv("FAKE_TEST_KEY", "secret-value")
    llm = assistants.build_llm(cfg, "m", None)
    assert llm.base_url == "https://api.example.test/v1" and llm.api_key == "secret-value"


def test_base_url_must_be_https():
    cfg = {**OPENAI_LIKE_CFG, "base_url": "http://insecure.example.test/v1"}
    with pytest.raises(ValueError, match="https://"):
        assistants.build_llm(cfg, "m", None)


def test_client_kwargs_only_apply_to_fields_the_class_has():
    assert assistants.build_llm(OPENAI_LIKE_CFG, "m", None, client_kwargs={"max_retries": 0}).max_retries == 0
    # temperature を持たないクライアントに、未知の引数を渡しても落ちず、渡されない
    assistants.build_llm(GATEWAY_CFG, "m", None, client_kwargs={"max_retries": 0})


def test_build_chain_omits_system_message_when_prompt_is_none():
    history = ConversationHistory()
    echo = RunnableLambda(lambda value: value.to_messages())
    with_system = assistants.build_chain("SYS", history, echo).invoke({"system_prompt": "SYS", "history": [], "input": "Q"})
    without = assistants.build_chain(None, history, echo).invoke({"system_prompt": "SYS", "history": [], "input": "Q"})
    assert isinstance(with_system[0], SystemMessage) and not any(isinstance(m, SystemMessage) for m in without)
    assert without[-1].content == "Q"


@pytest.mark.parametrize("stream", [False, True])
def test_follow_up_context_is_sent_but_not_duplicated_in_history(monkeypatch, stream):
    from langchain_core.messages import AIMessage

    class Chain:
        def invoke(self, payload):
            assert payload["input"] == "question + broadcast"
            return AIMessage(content="answer")

        def stream(self, payload):
            assert payload["input"] == "question + broadcast"
            yield AIMessage(content="answer")

    monkeypatch.setattr(assistants, "build_llm", lambda *args, **kwargs: object())
    monkeypatch.setattr(assistants, "build_chain", lambda *args, **kwargs: Chain())
    history = ConversationHistory()
    assistants.invoke_llm_step(
        assistant_name="example",
        assistant_cfg={},
        model="example",
        system_prompt="system",
        user_message="question + broadcast",
        history_user_message="question",
        history=history,
        temperature=0.7,
        stream=stream,
        on_chunk=(lambda text: None) if stream else None,
        costs={"default": {"input": 0.0, "output": 0.0}},
    )
    assert [message.content for message in history.get_messages()] == ["question", "answer"]


def test_api_key_env_in_config_drives_availability(monkeypatch):
    cfg = {**OPENAI_LIKE_CFG, "api_key_env": "FAKE_TEST_KEY"}
    assert assistant_availability.required_api_keys("X", cfg) == ("FAKE_TEST_KEY",)
    monkeypatch.delenv("FAKE_TEST_KEY", raising=False)
    assert assistant_availability.is_assistant_available("X", cfg) is False
    monkeypatch.setenv("FAKE_TEST_KEY", "v")
    assert assistant_availability.is_assistant_available("X", cfg) is True


def test_strata_config_enables_server_managed_web_search(monkeypatch):
    config = json.loads((REPO_ROOT / "ai_assistants_config.json").read_text(encoding="utf-8"))["Strata"]
    monkeypatch.setenv("STRATA_API_KEY", "test-key")
    monkeypatch.setattr(assistants, "_load_client_class", lambda _: FakeOpenAILike)
    assert assistants.web_search_tool_for("Strata", config) is None
    assert assistants.supports_web_search("Strata", config)

    llm = assistants.build_llm(config, config["models"][0], None, web_search=True)
    assert llm.base_url == "https://192.168.1.41:8443/v1"
    assert llm.api_key == "test-key"
    assert llm.model == "qwen3.8-flash-next-iq3_s"
    assert assistant_availability.is_assistant_available("Strata", config)
    assert llm.extra_body == {"strata_mcp": True}

    llm_without_search = assistants.build_llm(config, config["models"][0], None, web_search=False)
    assert llm_without_search.extra_body is None


def test_shipped_config_declares_opper_and_sakura_endpoints():
    config = json.loads((REPO_ROOT / "ai_assistants_config.json").read_text(encoding="utf-8"))
    opper = config["Opper"]
    assert opper["class"] == "ChatOpenAI" and opper["api_key_env"] == "OPPER_API_KEY"
    assert opper["base_url"] == "https://api.opper.ai/v3/compat"
    assert opper["web_search_tool"]["type"] == "opper:web_search"
    sakura = config["SakuraAI"]
    assert sakura["class"] == "ChatOpenAI" and sakura["api_key_env"] == "SAKURA_AI_API_KEY"
    assert sakura.get("web_search") is False
    assert sakura.get("quota", {}).get("limit") == 3000
    assert sakura.get("quota", {}).get("reserve") == 80
    assert sakura.get("quota", {}).get("max_session") == 6
    assert "gpt-oss-120b" in sakura["models"]
    assert assistants.web_search_tool_for("SakuraAI", sakura) is None
    assert assistants.web_search_tool_for("Opper", opper) == opper["web_search_tool"]
    assert assistants.web_search_tool_for("SakuraAI", {**sakura, "web_search": True}) == {"type": "web_search"}
    assert assistants.web_search_tool_for("ChatGPT", {"class": "ChatOpenAI"}) == {"type": "web_search"}
    enabled = {**sakura, "web_search": True, "web_search_tool": {"type": "browser_search"}}
    assert assistants.web_search_tool_for("SakuraAI", enabled) == {"type": "browser_search"}
    for name, entry in config.items():
        assert str(entry.get("base_url", "https://")).startswith("https://"), name
