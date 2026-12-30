"""Negotiated mono Opus over Era's private call. Old clients keep their PCM wire format.

Microphone packets carry two 40 ms frames and a capture counter. Speaker packets
carry one 40 ms frame and the exact samples to play, excluding codec priming
and padding. Each TTS phrase starts a new independent stream.
"""
from __future__ import annotations

import struct


NAME = "opus1"
TAG = b"O1"
INPUT = struct.Struct("<2sHI")   # tag, first frame size, capture sequence
OUTPUT = struct.Struct("<I2sHHH")  # turn, tag, first frame, skip, keep
SAMPLES = 1920                    # 40 ms at 48 kHz
MIC_SAMPLES = 1280                # 80 ms at 16 kHz
MAX_PACKET = 1275


def incoming(data: bytes):
    if not INPUT.size + 2 <= len(data) <= INPUT.size + MAX_PACKET * 2:
        raise ValueError("Неверный размер звукового пакета.")
    tag, n, seq = INPUT.unpack_from(data)
    if tag != TAG or not (1 <= n <= MAX_PACKET and 1 <= len(data)-INPUT.size-n <= MAX_PACKET):
        raise ValueError("Повреждён заголовок звука.")
    split = INPUT.size+n
    return seq, data[INPUT.size:split], data[split:]


def _encoder():
    import av

    enc = av.CodecContext.create("libopus", "w")
    enc.sample_rate, enc.layout, enc.format = 48000, "mono", "s16"
    enc.bit_rate = 64000
    enc.options = {"application": "audio", "vbr": "constrained", "frame_duration": "40"}
    enc.open()
    if enc.frame_size != SAMPLES or not enc.extradata or not enc.extradata.startswith(b"OpusHead"):
        raise ValueError("Недоступен поток Opus для телефона.")
    return enc


def encode(turn: int, rate: int, pcm: bytes):
    """Encode a bounded TTS part, retaining the duration of the original PCM."""
    import av
    import numpy as np

    if not 8000 <= rate <= 96000 or not pcm or len(pcm) % 2:
        raise ValueError("Неверные параметры речи.")
    enc = _encoder()
    leading = int.from_bytes(enc.extradata[10:12], "little")
    source = av.AudioFrame.from_ndarray(np.frombuffer(pcm, dtype="<i2").reshape(1, -1),
                                       format="s16", layout="mono")
    source.sample_rate = rate
    resample = av.AudioResampler(format="s16", layout="mono", rate=48000)
    frames = resample.resample(source) + resample.resample(None)
    left = sum(frame.samples for frame in frames)
    if left <= 0 or abs(left - len(pcm)*24000/rate) > 1:
        raise ValueError("Не удалось сохранить длину речи.")
    packets = [p for frame in frames for p in enc.encode(frame)]
    packets.extend(enc.encode(None))
    result = []
    for i, packet in enumerate(packets):
        skip = leading if i == 0 else 0
        keep = min(SAMPLES-skip, left)
        if not (1 <= packet.size <= MAX_PACKET and 0 < keep <= SAMPLES):
            raise ValueError("Некорректная длина пакета Opus.")
        result.append((OUTPUT.pack(turn, TAG, int(i == 0), skip, keep) + bytes(packet), keep/48000))
        left -= keep
        if not left:
            break
    if left:
        raise ValueError("Не хватает конца записи.")
    return result


class Microphone:
    def __init__(self):
        self.reset()

    def reset(self):
        import av

        self.decoder = av.CodecContext.create("libopus", "r")
        self.decoder.layout, self.decoder.format = "mono", "s16"
        self.decoder.sample_rate = 48000
        self.decoder.open()
        self.resample = av.AudioResampler(format="s16", layout="mono", rate=16000)
        self.expected = None

    def decode(self, data):
        import av

        seq, a, b = incoming(data)
        gap = self.expected is not None and self.expected != seq
        if gap:
            self.reset()
        self.expected = (seq+1) & 0xffffffff
        output = bytearray()
        for packet in (a, b):
            frames = self.decoder.decode(av.Packet(packet))
            if len(frames) != 1 or frames[0].samples != SAMPLES:
                raise ValueError("Неверная длительность фрагмента микрофона.")
            for frame in self.resample.resample(frames[0]):
                output.extend(memoryview(frame.planes[0])[:frame.samples*2])
        if not 2*(MIC_SAMPLES-64) <= len(output) <= MIC_SAMPLES*2:
            raise ValueError("Не удалось привести запись к 16 кГц.")
        return bytes(output), gap


def negotiate(offer):
    """Refuse the optional codec before capture if this PyAV lacks either half."""
    if offer != NAME:
        return None
    try:
        _encoder()
        return Microphone()
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError, TypeError):
        return None
