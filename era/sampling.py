"""Request settings for the actual model and its thinking mode.

Qwen3.8-Flash-Next's official model card (Best Practices):
https://huggingface.co/Qwen/Qwen3.8-Flash-Next#best-practices
The legacy Ornith profiles apply only to other models for compatibility.
Mistral 5 Nano (brain.backend: mistral, server chonk.cpp) gets its own card
values: temperature 1.0, top_p 1.0, min_p 0.005, no penalties, and the
levels low | high | max — it has no mode without reasoning.
"""
from __future__ import annotations

from era import backends, config

_QWEN_THINKING = {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
                  "presence_penalty": 0.0, "repetition_penalty": 1.0}
_QWEN_INSTRUCT = {**_QWEN_THINKING, "temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5}
_LEGACY_GENERAL = {"temperature": 1.0, "top_p": 0.95, "top_k": 20,
                   "presence_penalty": 1.5, "repetition_penalty": 1.0}
_LEGACY_PRECISE = {**_LEGACY_GENERAL, "temperature": 0.6, "presence_penalty": 0.0}
_OFF = {"none", "off", "minimal", "disabled", "false"}


def basalt_effort(value) -> str:
    """The four reasoning levels understood by the Qwen4 encoder."""
    level = str(value).strip().lower()
    if level in _OFF or level in ("", "no_think"):
        return "none"
    return {"medium": "high", "max": "xhigh", "maximum": "xhigh"}.get(level, level)


def _basalt_history(message: dict) -> dict:
    """Let Qwen read the local error result of an incomplete tool call.

    Basalt rejects an empty name even in past turns. Label only the HTTP copy
    of the failed call. The executor and journal retain the original.
    """
    if message.get("role") != "assistant" or not message.get("tool_calls"):
        return message
    calls = []
    for call in message["tool_calls"]:
        fn = call.get("function") or {}
        if not isinstance(fn.get("name"), str) or not fn["name"].strip():
            call = {**call, "function": {**fn, "name": "invalid_tool_call"}}
        calls.append(call)
    return {**message, "tool_calls": calls}


def is_qwen_flash(model):
    return "qwen3.8-flash-next" in str(model).lower()


def is_qwen4(model):
    return "qwen4-" in str(model).lower() or str(model).lower() == "qwen4"


def sampling(precise=False, *, thinking=True, cfg=None, model=None):
    """Select the model/mode profile; precise is only a legacy hint.

    Mode-specific overrides: brain.sampling_thinking / sampling_instruct.
    Mistral ignores both: its profile is fixed by the model card.
    """
    brain = cfg if cfg is not None else config.load().get("brain", {})
    if brain.get("backend") == "api":
        return {}  # The provider chooses its own defaults, independent of model name.
    if backends.is_basalt(brain):
        # Match the local Basalt speed probe. The Flash-Next repetition
        # penalties in an existing config also affect greedy tool calls.
        return {"temperature": brain.get("basalt_temperature", 0)}
    if backends.is_chonk(brain):
        return backends.sampling()
    active = model or brain.get("model")
    qwen = is_qwen_flash(active) or is_qwen4(active) or (not active and brain.get("backend") == "qwen4")
    out = dict((_QWEN_THINKING if thinking else _QWEN_INSTRUCT) if qwen else
               (_LEGACY_PRECISE if precise else _LEGACY_GENERAL))
    for key in out:
        if brain.get(key) is not None:
            out[key] = brain[key]
    if precise and not qwen:
        for key in ("temperature", "presence_penalty"):
            if brain.get(key + "_precise") is not None:
                out[key] = brain[key + "_precise"]
    overrides = brain.get("sampling_thinking" if thinking else "sampling_instruct") or {}
    out.update({key: value for key, value in overrides.items() if key in out and value is not None})
    return out


def _api_message(message: dict) -> dict:
    """Keep local journal metadata and private reasoning out of API history."""
    role = message["role"]
    out = {"role": role, "content": message.get("content")}
    if role == "tool":
        out["tool_call_id"] = message["tool_call_id"]
    elif role == "assistant" and message.get("tool_calls"):
        calls = []
        for i, call in enumerate(message["tool_calls"]):
            function = call.get("function") or {}
            calls.append({
                "id": call.get("id") or f"call_{i}", "type": "function",
                "function": {"name": function.get("name"), "arguments": function.get("arguments") or "{}"},
            })
        out["tool_calls"] = calls
    return out


def prepare_request(payload, cfg=None):
    """Resolve settings at the HTTP boundary, including non-thinking retries."""
    brain = cfg if cfg is not None else config.load().get("brain", {})
    if brain.get("backend") == "api":
        from era.model_api import token_field

        # Limit auxiliary requests (router, vision, verifier) just like chat.
        cap = int(brain.get("max_tokens") or 4096)
        limit = int(payload.get("max_tokens") or payload.get("max_completion_tokens") or cap)
        out = {key: payload[key] for key in ("stream", "tools", "tool_choice", "response_format")
               if key in payload}
        out["model"] = brain["model"]
        out["messages"] = [_api_message(msg) for msg in payload["messages"]]
        out[token_field(brain)] = max(1, min(cap, limit))
        return out
    out = dict(payload)
    if backends.is_basalt(brain):
        out["model"] = brain["model"]
        if "messages" in out:
            out["messages"] = [_basalt_history(message) for message in out["messages"]]
        out.pop("reasoning_budget_tokens", None)  # Strata-specific
        effort = basalt_effort(out.get("reasoning_effort", brain.get("reasoning_effort", "none")))
        kwargs = dict(out.get("chat_template_kwargs") or {})
        if effort == "none" or kwargs.get("enable_thinking") is False:
            effort = "none"
            kwargs.update(enable_thinking=False)
            out["chat_template_kwargs"] = kwargs
        out["reasoning_effort"] = effort
        return {**sampling(cfg=brain), **out}
    effort = out.setdefault("reasoning_effort", brain.get("reasoning_effort", "xhigh"))
    if backends.is_chonk(brain):
        # Mistral: уровень none/off превратился бы в high — берём самый короткий;
        # поля шаблона Qwen и штрафы за повторы серверу не нужны
        out["reasoning_effort"] = backends.effort(effort)
        out.pop("chat_template_kwargs", None)
        return {**backends.sampling(), **out}
    kwargs = dict(out.get("chat_template_kwargs") or {})
    thinking = effort is not False and str(effort).lower() not in _OFF
    if "enable_thinking" in kwargs:
        thinking = kwargs["enable_thinking"] is not False
    settings = sampling(thinking=thinking, cfg=brain, model=out.get("model"))
    out = {**settings, **out}
    active = out.get("model", brain.get("model"))
    if is_qwen_flash(active) or is_qwen4(active):
        kwargs.setdefault("enable_thinking", thinking)
        kwargs.setdefault("preserve_thinking", True)
        out["chat_template_kwargs"] = kwargs
    return out
