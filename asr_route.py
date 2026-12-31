"""Pick GigaAM-v4 vs Whisper for one AI-clips ASR window."""
from __future__ import annotations

GIGAAM_LANGS = frozenset({"ru", "en"})
# 78-way tinylid: below this the top language is treated as unsure.
LID_MIN_PROB = 0.45


def _norm_lang(code: str) -> str:
    raw = (code or "").strip().lower().replace("_", "-")
    if not raw or raw in {"other", "nospeech", "und"}:
        return ""
    return raw.split("-", 1)[0]


def choose_asr_backend(
    *,
    lid_lang: str = "",
    lid_prob: float = 0.0,
    helix_lang: str = "",
    lid_ok: bool = False,
) -> str:
    """Return ``gigaam`` or ``whisper``.

    Confident LID wins. If LID is missing or unsure, Helix VOD language is a
    hint. Anything else goes to Whisper so a non-ru/en window is not forced
    through GigaAM-v4.
    """
    lang = _norm_lang(lid_lang)
    helix = _norm_lang(helix_lang)
    try:
        prob = float(lid_prob)
    except (TypeError, ValueError):
        prob = 0.0
    if lid_ok and lang and prob >= LID_MIN_PROB:
        return "gigaam" if lang in GIGAAM_LANGS else "whisper"
    if helix in GIGAAM_LANGS:
        return "gigaam"
    return "whisper"


if __name__ == "__main__":
    assert choose_asr_backend(lid_lang="ru", lid_prob=0.9, lid_ok=True) == "gigaam"
    assert choose_asr_backend(lid_lang="en-US", lid_prob=0.8, lid_ok=True) == "gigaam"
    assert choose_asr_backend(lid_lang="uk", lid_prob=0.91, lid_ok=True) == "whisper"
    assert (
        choose_asr_backend(
            lid_lang="ru", lid_prob=0.2, helix_lang="uk", lid_ok=True
        )
        == "whisper"
    )
    assert (
        choose_asr_backend(lid_lang="", lid_prob=0.0, helix_lang="ru", lid_ok=False)
        == "gigaam"
    )
    assert choose_asr_backend(lid_ok=False, helix_lang="other") == "whisper"
    print("asr_route ok")
