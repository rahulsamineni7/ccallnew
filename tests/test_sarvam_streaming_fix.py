import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_groq
from agent_groq import GroqAgent, _split_stream_chunk


def _drain_tokens(tokens):
    """Simulate the streaming drain loop using _split_stream_chunk + tiny-ack rules."""
    sentence_buf = ""
    spoken = []
    sentences_spoken = 0
    turn_stopped_early = False

    for token in tokens:
        sentence_buf += token
        while sentence_buf:
            kind, chunk, tail = _split_stream_chunk(sentence_buf, bool(spoken))
            if not kind:
                break
            sentence_buf = tail
            is_terminal = kind == "terminal"
            clean = chunk.strip()
            if len(clean) < 3:
                continue

            is_question = "?" in clean or "؟" in clean
            spoken.append(clean)
            if is_terminal or is_question:
                sentences_spoken += 1

            is_just_greeting = (
                clean.strip(" !.,?").lower()
                in ("నమస్కారం", "నమస్తే", "హలో", "hello", "hi", "hey", "namaste", "namaskaram")
                or len(clean.strip().split()) <= 1
            )
            is_tiny_ack = (
                is_terminal
                and not is_question
                and len(clean) < 22
                and sentences_spoken <= 1
            )
            if not is_just_greeting and not is_tiny_ack and (is_question or is_terminal or sentences_spoken >= 1):
                turn_stopped_early = True
                sentence_buf = ""
                break

        if turn_stopped_early:
            break

    if not turn_stopped_early and sentence_buf.strip():
        spoken.append(sentence_buf.strip())
        sentence_buf = ""

    return spoken, sentence_buf


def test_split_stream_chunk_prevents_midword_leak_after_period():
    kind, chunk, tail = _split_stream_chunk("మాట స్పష్టంగా వినిపించలేదు. మీరు అప", has_spoken=False)
    assert kind == "terminal"
    assert chunk == "మాట స్పష్టంగా వినిపించలేదు."
    assert tail == " మీరు అప"

    kind2, chunk2, tail2 = _split_stream_chunk("అపాయింట్‌మెంట్ బుక్ చేస్తాను. ఏ", has_spoken=False)
    assert kind2 == "terminal"
    assert chunk2 == "అపాయింట్‌మెంట్ బుక్ చేస్తాను."
    assert tail2 == " ఏ"


def test_split_stream_chunk_clause_splits_exactly_at_comma_or_space():
    # Live Sarvam chunk: comma followed by next word prefix " మీ"
    kind, chunk, tail = _split_stream_chunk("క్షమించండి అండి, మీ", has_spoken=False)
    assert kind == "clause"
    assert chunk == "క్షమించండి అండి,"
    assert tail == " మీ"

    # Long first chunk without punctuation ending mid-word must split at preceding space
    kind_sp, chunk_sp, tail_sp = _split_stream_chunk(
        "నమస్కారం అండి డాక్టర్ లక్ష్మి కొండూరు అప", has_spoken=False
    )
    assert kind_sp == "clause"
    assert chunk_sp == "నమస్కారం అండి డాక్టర్ లక్ష్మి కొండూరు "
    assert tail_sp == "అప"

    # Once part of the turn has already spoken, comma does not trigger another clause split
    assert _split_stream_chunk("క్షమించండి అండి, మీ", has_spoken=True) == (None, "", "క్షమించండి అండి, మీ")

    # Thousands separator comma inside numbers must not split a clause
    assert _split_stream_chunk("కన్సల్టేషన్ ఫీజు 1,500 రూపాయలు", has_spoken=False) == (
        None,
        "",
        "కన్సల్టేషన్ ఫీజు 1,500 రూపాయలు",
    )


def test_split_stream_chunk_abbreviation_and_telugu_suffix_guards():
    # "డా." (Dr.) and "Dr." and decimal "4.30" are skipped until real terminator
    kind, chunk, tail = _split_stream_chunk(
        "డా. లక్ష్మి కొండూరు గారి క్లినిక్. మీరు", has_spoken=False
    )
    assert kind == "terminal"
    assert chunk == "డా. లక్ష్మి కొండూరు గారి క్లినిక్."
    assert tail == " మీరు"

    kind_en, chunk_en, tail_en = _split_stream_chunk(
        "Dr. Konduru has a slot at 4.30 today. Shall I book?", has_spoken=False
    )
    assert kind_en == "terminal"
    assert chunk_en == "Dr. Konduru has a slot at 4.30 today."
    assert tail_en == " Shall I book?"

    # Telugu word ending in "-కు." (e.g. "గంటలకు.") must NOT be skipped as "కు." honorific
    kind_te, chunk_te, tail_te = _split_stream_chunk(
        "రెండు గంటలకు. ఏ రోజు కావాలి?", has_spoken=False
    )
    assert kind_te == "terminal"
    assert chunk_te == "రెండు గంటలకు."
    assert tail_te == " ఏ రోజు కావాలి?"


def test_drain_simulation_preserves_words_and_continues_tiny_ack():
    # Live Sarvam sequence: comma + next sentence partial token + next sentence prefix
    spoken, rem = _drain_tokens([
        "క్షమించండి అండి, మీ",
        " మాట స్పష్టంగా వినిపించలేదు. మీరు అప",
        "పాయింట్‌మెంట్ కోసం ఏ రోజు చూద్దాం?",
    ])
    assert spoken == ["క్షమించండి అండి,", "మీ మాట స్పష్టంగా వినిపించలేదు."]
    assert rem == ""

    # Greeting + full sentence in one chunk drains cleanly without trailing next-sentence words
    spoken2, rem2 = _drain_tokens([
        "నమస్కారం! డాక్టర్ లక్ష్మి కొండూరు గారి క్లినిక్‌కు కాల్ చేసినందుకు ధన్యవాదాలు. నేను మీకు ఎలా",
    ])
    assert spoken2 == [
        "నమస్కారం!",
        "డాక్టర్ లక్ష్మి కొండూరు గారి క్లినిక్‌కు కాల్ చేసినందుకు ధన్యవాదాలు.",
    ]
    assert rem2 == ""

    # Tiny acknowledgment (<22 chars) continues into follow-up question instead of stopping silently
    spoken3, rem3 = _drain_tokens([
        "అవునండి. ఏ రోజు సమయం కావాలి? మరో",
    ])
    assert spoken3 == ["అవునండి.", "ఏ రోజు సమయం కావాలి?"]
    assert rem3 == ""

    # Tiny ack followed by unpunctuated tail at EOF flushes tail rather than dropping it
    spoken4, rem4 = _drain_tokens(["సరే అండి. ", "రేపు ఉదయం 10 గంటలకు బుక్ చేయమంటారా"])
    assert spoken4 == ["సరే అండి.", "రేపు ఉదయం 10 గంటలకు బుక్ చేయమంటారా"]
    assert rem4 == ""


def test_sarvam_tune_rotate_and_warm_routing():
    agent = GroqAgent.__new__(GroqAgent)
    agent._use_sarvam_llm = True
    agent._sarvam_model_id = "sarvam-105b-conversations"
    agent._use_groq_primary = True
    agent._groq_model_id = "openai/gpt-oss-120b"
    agent._is_gptoss = True
    agent._groq_temperature = 0.1
    agent._sanitize_history_for_harmony = lambda msgs: msgs

    # Check _groq_tune on Sarvam removes Groq-only reasoning params
    sk = agent._groq_tune({
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "check_availability"}}],
        "reasoning_format": "hidden",
        "reasoning_effort": "low",
    })
    assert sk["model"] == "sarvam-105b-conversations"
    assert "reasoning_format" not in sk
    assert "reasoning_effort" not in sk

    # Simulate _rotate_client() 429 fallback from Sarvam to Groq pool
    orig_clients = GroqAgent._groq_clients
    try:
        fake_groq = object()
        GroqAgent._groq_clients = [fake_groq]
        rotated = agent._rotate_client()
        assert rotated is fake_groq
        assert agent._use_sarvam_llm is False
        retuned = agent._groq_tune(dict(sk))
        assert retuned["model"] == "openai/gpt-oss-120b"
        assert retuned["reasoning_format"] == "hidden"
        assert retuned["tools"] == sk["tools"]
    finally:
        GroqAgent._groq_clients = orig_clients

    # Verify _llm_warm uses _groq_tune so Sarvam gets sarvam-105b-conversations, not _groq_model_id
    captured = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(choices=[])

    agent._use_sarvam_llm = True
    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    asyncio.run(agent._llm_warm([{"role": "user", "content": "ping"}], max_tokens=4, temperature=0.0))
    assert captured["model"] == "sarvam-105b-conversations"
    assert "reasoning_format" not in captured
