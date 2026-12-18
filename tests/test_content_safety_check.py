from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot.core.message.components import Plain, Reply
from bot.core.pipeline.content_safety_check.stage import ContentSafetyCheckStage
from bot.core.pipeline.content_safety_check.strategies.strategy import (
    StrategySelector,
)


@pytest.mark.asyncio
async def test_content_safety_checks_combined_message_text_once():
    event = SimpleNamespace(
        is_at_or_wake_command=False,
        get_message_str=lambda: "current message",
        get_messages=lambda: [Reply(id="1", message_str="quoted message")],
        stop_event=Mock(),
    )
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = SimpleNamespace(check=Mock(return_value=(True, "")))

    async for _ in stage.process(event):
        pass

    stage.strategy_selector.check.assert_called_once_with(
        "current message\nquoted message"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "keyword", "check_text", "expected_stopped"),
    [
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "淀粉砖",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="", chain=[Plain("引用中包含淀粉砖")]),
            "淀粉砖",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "^你说呢\n引用中包含淀粉砖$",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "淀粉砖",
            "",
            False,
        ),
    ],
)
async def test_content_safety_checks_quoted_text_only_for_inbound_messages(
    reply: Reply,
    keyword: str,
    check_text: str | None,
    expected_stopped: bool,
):
    stopped = False

    def stop_event() -> None:
        nonlocal stopped
        stopped = True

    event = SimpleNamespace(
        is_at_or_wake_command=False,
        get_message_str=lambda: "你说呢",
        get_messages=lambda: [reply],
        stop_event=stop_event,
    )
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = StrategySelector(
        {
            "internal_keywords": {
                "enable": True,
                "extra_keywords": [keyword],
            },
            "baidu_aip": {"enable": False},
        }
    )

    async for _ in stage.process(event, check_text=check_text):
        pass

    assert stopped is expected_stopped


def test_keywords_strategy_survives_corrupt_internal_wordlist(tmp_path, monkeypatch):
    """A broken unfit_words file must be skipped, not crash the pipeline."""
    import bot.core.pipeline.content_safety_check.strategies.keywords as kw_mod

    bad = tmp_path / "unfit_words"
    bad.write_text("not base64!", encoding="utf-8")
    monkeypatch.setattr(kw_mod, "Path", lambda _file: bad)

    strategy = kw_mod.KeywordsStrategy(["淀粉砖"])

    ok, _info = strategy.check("普通内容 淀粉砖")
    assert ok is False  # extra_keywords still active
    assert strategy.keywords == ["淀粉砖"]


def test_keywords_strategy_loads_internal_wordlist(tmp_path, monkeypatch):
    """A valid base64-encoded unfit_words file feeds the internal keyword list."""
    import base64
    import json

    import bot.core.pipeline.content_safety_check.strategies.keywords as kw_mod

    wordlist = tmp_path / "unfit_words"
    wordlist.write_text(
        base64.b64encode(json.dumps({"keywords": ["违禁词"]}).encode()).decode(),
        encoding="utf-8",
    )
    monkeypatch.setattr(kw_mod, "Path", lambda _file: wordlist)

    strategy = kw_mod.KeywordsStrategy([])

    ok, _info = strategy.check("这里有违禁词")
    assert ok is False
