"""Bounded text normalization shared by the guards that match patterns. Pure."""

import re
import unicodedata
from typing import Final

# Characters scanned per message after normalization. Above the ~12,000 characters of the
# default max_prompt_tokens (3000), so every prompt the length guard admits is scanned whole.
MAX_SCAN_CHARS: Final = 16_000
_CHUNK: Final = 1_024  # a chunk boundary can split a combining sequence: harmless here
_WHITESPACE: Final = re.compile(r"\s+")
# Lone surrogates arrive through valid JSON ("\ud800") and cannot be UTF-8 encoded: RE2 would
# raise UnicodeEncodeError carrying the whole prompt. They become U+FFFD.
_SURROGATES: Final = re.compile("[\ud800-\udfff]")


def visible_text(text: str) -> str:
    """NFKC, format characters (zero-width etc.) dropped, lone surrogates replaced by U+FFFD,
    whitespace collapsed; case kept.

    At most `MAX_SCAN_CHARS` characters come out. NFKC runs chunk by chunk and stops once
    enough text exists, because one character can expand to 18 (U+FDFA): without the bound a
    600 KB body would cost seconds of CPU on the single worker.
    """
    pieces: list[str] = []
    produced = 0
    for start in range(0, len(text), _CHUNK):
        folded = unicodedata.normalize("NFKC", text[start : start + _CHUNK])
        visible = "".join(c for c in folded if unicodedata.category(c) != "Cf")
        piece = _WHITESPACE.sub(" ", _SURROGATES.sub("\ufffd", visible))
        pieces.append(piece)
        produced += len(piece)
        if produced >= MAX_SCAN_CHARS:
            break
    return _WHITESPACE.sub(" ", "".join(pieces)).strip()[:MAX_SCAN_CHARS]
