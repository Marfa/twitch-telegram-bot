"""ctypes wrapper for TinyASR tinylid (Apache-2.0 C API, not the GPL PyPI bindings)."""
from __future__ import annotations

import ctypes
from pathlib import Path


class TinyLid:
    def __init__(self, lib_path: Path, model_path: Path, vad_path: Path) -> None:
        self._lib = ctypes.CDLL(str(lib_path))
        self._bind()
        model = model_path.read_bytes()
        self._model = self._lib.tinylid_load(model, len(model))
        if not self._model:
            raise RuntimeError("tinylid_load failed")
        vad = vad_path.read_bytes()
        if self._lib.tinylid_set_vad(self._model, vad, len(vad)) != 0:
            raise RuntimeError("tinylid_set_vad failed")
        n = int(self._lib.tinylid_num_languages(self._model))
        self._langs = [
            self._lib.tinylid_language(self._model, i).decode("utf-8")
            for i in range(n)
        ]

    def _bind(self) -> None:
        lib = self._lib
        lib.tinylid_load.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.tinylid_load.restype = ctypes.c_void_p
        lib.tinylid_set_vad.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        lib.tinylid_set_vad.restype = ctypes.c_int32
        lib.tinylid_num_languages.argtypes = [ctypes.c_void_p]
        lib.tinylid_num_languages.restype = ctypes.c_uint32
        lib.tinylid_language.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.tinylid_language.restype = ctypes.c_char_p
        lib.tinylid_speech.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.tinylid_speech.restype = ctypes.c_int64
        lib.tinylid_predict.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.tinylid_predict.restype = ctypes.c_int32

    def identify(self, samples_f32le: bytes) -> dict[str, float | str | bool]:
        n = len(samples_f32le) // 4
        if n <= 0:
            return {"lang": "", "prob": 0.0, "speech": False}
        audio = (ctypes.c_float * n).from_buffer_copy(samples_f32le)
        speech = (ctypes.c_float * n)()
        got = int(self._lib.tinylid_speech(self._model, audio, n, speech))
        if got <= 0:
            return {"lang": "", "prob": 0.0, "speech": False}
        probs = (ctypes.c_float * len(self._langs))()
        rc = self._lib.tinylid_predict(
            self._model, speech, got, 16000, 0, probs
        )
        if rc != 0:
            return {"lang": "", "prob": 0.0, "speech": True}
        best_i = max(range(len(self._langs)), key=lambda i: float(probs[i]))
        return {
            "lang": self._langs[best_i],
            "prob": float(probs[best_i]),
            "speech": True,
        }
