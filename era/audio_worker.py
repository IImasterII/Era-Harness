"""Persistent, restartable audio models; native hangs cannot trap the UI."""
from __future__ import annotations

import multiprocessing as mp
import os
import threading
import time


def _serve(connection, kind: str, cfg: dict, data_dir: str):
    try:
        # Потоки ЦП можно поднять через cfg (stt.threads): распознавание —
        # короткие всплески, ЦП у Эры и Strata свободен.
        threads = max(1, int(cfg.get("threads", 2)))
        os.environ["OMP_NUM_THREADS"] = str(threads)
        os.environ["MKL_NUM_THREADS"] = str(threads)
        from era import config
        import torch

        torch.set_num_threads(threads)
        torch.set_num_interop_threads(1)
        config.DATA_DIR = data_dir
        config.CACHE_DIR = os.path.join(data_dir, "cache")
        if kind == "stt":
            from era.stt import STT

            model = STT.from_config(cfg)
        else:
            from era.tts import TTS

            model = TTS.from_config(cfg)
        connection.send((True, {"on_gpu": getattr(model, "on_gpu", False),
                                "sample_rate": getattr(model, "sample_rate", 16000)}))
        while True:
            method, args = connection.recv()
            if method == "close":
                return
            try:
                connection.send((True, getattr(model, method)(*args)))
            except Exception as error:
                connection.send((False, f"{type(error).__name__}: {error}"))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as error:
        try:
            connection.send((False, f"{type(error).__name__}: {error}"))
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        connection.close()


class AudioModel:
    def __init__(self, kind: str, cfg: dict, *, timeout: float = 30,
                 startup_timeout: float = 120) -> None:
        self.kind, self.cfg = kind, dict(cfg)
        self.voice_profile = ""
        self.timeout, self.startup_timeout = timeout, startup_timeout
        self.on_gpu = False
        self.sample_rate = 44100 if kind == "tts" else 16000
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._process = self._connection = None

    def _receive(self, timeout: float):
        deadline = time.monotonic() + timeout
        while not self._connection.poll(0.05):
            if self._closed.is_set():
                raise RuntimeError(f"{self.kind}: завершение работы")
            if not self._process.is_alive():
                raise RuntimeError(f"{self.kind}: процесс модели завершился")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.kind}: модель не ответила за {timeout:g} с")
        ok, result = self._connection.recv()
        if not ok:
            raise RuntimeError(f"{self.kind}: {result}")
        return result

    def _discard(self) -> None:
        proc, conn = self._process, self._connection
        self._process = self._connection = None
        if proc is not None:
            if proc.is_alive():
                proc.terminate()
            proc.join(timeout=2)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2)
            proc.close()
        if conn is not None:
            conn.close()

    def _start(self) -> None:
        from era import config

        context = mp.get_context("spawn")
        self._connection, child = context.Pipe()
        self._process = context.Process(
            target=_serve, args=(child, self.kind, self.cfg, config.DATA_DIR),
            name=f"era-{self.kind}", daemon=True)
        self._process.start()
        child.close()
        info = self._receive(self.startup_timeout)
        self.on_gpu, self.sample_rate = info["on_gpu"], info["sample_rate"]

    def warmup(self) -> None:
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError(f"{self.kind}: модель закрыта")
            if self._process is None:
                try:
                    self._start()
                except Exception:
                    self._discard()
                    raise

    def _call(self, method, *args):
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError(f"{self.kind}: модель закрыта")
            try:
                if self._process is None:
                    self._start()
                self._connection.send((method, args))
                return self._receive(self.timeout)
            except Exception:
                self._discard()
                raise

    def transcribe(self, audio, sr=16000):
        return self._call("transcribe", audio, sr)

    def speech(self, text):
        return self._call("speech", text, self.voice_profile)

    def say(self, text, path=None):
        return self._call("say", text, path, self.voice_profile)

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._discard()
