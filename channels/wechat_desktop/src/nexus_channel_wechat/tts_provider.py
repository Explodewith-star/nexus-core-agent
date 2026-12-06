"""Select the same configured voice for the channel and its audition probe."""

from __future__ import annotations

import math

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.doubao_tts import DoubaoTts
from nexus_channel_wechat.qwen_clone_tts import VOICE, QwenCloneTts
from nexus_channel_wechat.tts import SiliconFlowTts, TtsError, VivianTts

type TtsClient = DoubaoTts | QwenCloneTts | SiliconFlowTts | VivianTts


def selected_provider(config: ChannelConfig) -> str:
    return config.voice_tts_provider or ("vivian" if config.voice_vivian_port else "siliconflow")


def voice_description(config: ChannelConfig) -> str:
    provider = selected_provider(config)
    if provider == "doubao":
        speaker = config.voice_doubao_speaker
    elif provider == "qwen_clone":
        speaker = f"{VOICE} model_size={config.voice_qwen_model_size}"
    elif provider == "vivian":
        speaker = "Vivian"
    elif provider == "siliconflow":
        reference = config.voice_tts_reference_wav
        speaker = reference.stem if reference else config.voice_tts_voice
    else:
        return "provider=unknown"
    budget = config.voice_tts_timeout_seconds
    if provider == "vivian":
        budget = min(budget, 16.0)
    return f"provider={provider} speaker={speaker} timeout_s={budget:g}"


def build_tts(config: ChannelConfig, *, warmup_local: bool = True) -> TtsClient:
    provider = selected_provider(config)
    if not math.isfinite(config.voice_tts_timeout_seconds) or config.voice_tts_timeout_seconds <= 0:
        raise TtsError("tts_timeout_config_invalid")
    if provider == "doubao":
        if not config.voice_doubao_api_key:
            raise TtsError("tts_doubao_key_missing")
        if not all("!" <= c <= "~" for c in config.voice_doubao_api_key):
            raise TtsError("tts_doubao_key_invalid")
        if not all(math.isfinite(s) for s in (config.voice_min_seconds, config.voice_max_seconds)):
            raise TtsError("tts_doubao_duration_invalid")
        return DoubaoTts(config)
    if provider == "qwen_clone":
        client = QwenCloneTts(config)
        if warmup_local:
            try:
                client.start()
            except BaseException:
                client.close()
                raise
        return client
    if provider == "vivian":
        if not config.voice_vivian_port:
            raise TtsError("tts_vivian_port_missing")
        return VivianTts(config.voice_vivian_port, timeout_seconds=config.voice_tts_timeout_seconds)
    if provider == "siliconflow":
        if not config.voice_tts_api_key:
            raise TtsError("tts_siliconflow_key_missing")
        return SiliconFlowTts.from_config(config)
    raise TtsError("tts_provider_unknown")
