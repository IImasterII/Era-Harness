"""Русские дикторы Tera. Темп задаётся при синтезе, высоту голоса не меняем."""
from dataclasses import dataclass


@dataclass(frozen=True)
class VoiceProfile:
    title: str
    note: str
    voice: str
    duration_scale: float

    def settings(self, key: str) -> dict:
        return {"voice": self.voice, "duration_scale": self.duration_scale, "timbre": key}


PROFILES = {
    "onboard": VoiceProfile("Бортовой", "Чёткий мужской голос, живой темп", "ru_m5", .94),
    "baritone": VoiceProfile("Баритон", "Тёплый мужской голос без электроники", "ru_m1", .98),
    "alto": VoiceProfile("Альт", "Низкий и спокойный женский голос", "ru_f2", 1.01),
    "soft": VoiceProfile("Мягкий", "Светлый женский голос", "ru_f1", 1.08),
}


def assistant_name(cfg: dict) -> str:
    """Имя собеседника по диктору, независимо от темы окна и имени владельца.

    При ручном выборе диктора тембр и темп могут не совпадать с пресетом.
    Принимает полную конфигурацию или её секцию tts.
    """
    tts = cfg.get("tts", cfg) or {}
    voice = str(tts.get("voice") or "").strip().casefold()
    if not voice:
        profile = PROFILES.get(tts.get("timbre", "soft"))
        voice = profile.voice if profile else ""
    return "Квазар" if voice.startswith(("ru_m", "eng_m")) else "Эра"


def current(cfg: dict) -> str:
    key = cfg.get("timbre", "soft")
    profile = PROFILES.get(key)
    if (profile and cfg.get("voice", "ru_f1") == profile.voice
            and cfg.get("duration_scale", 1.08) == profile.duration_scale):
        return key
    return ""


def choices():
    return [{"id": key, "title": p.title, "note": p.note,
             "assistant_name": assistant_name(p.settings(key))} for key, p in PROFILES.items()]
