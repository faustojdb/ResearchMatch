"""Research-domain names, compared without caring how they were typed.

A commit's ``domain`` is free text, so the same field arrives as "Machine Learning",
"machine_learning", "ML" or "machine-learning". These helpers give two views of a name:

- ``canonical_domain``: the name cleaned up and with common abbreviations spelled out
  ("ML systems" -> "machine learning systems"). This is the text to compare semantically.
- ``domain_key``: the canonical name with plurals folded, for deciding that two names are
  the *same* field ("Databases" and "database").

Nothing here decides that two different fields are related; that takes the embedding model
and is done by the matching engine. No stored value is rewritten: commits keep the domain
as their author wrote it.
"""
from __future__ import annotations

import re
import unicodedata
from typing import List, Optional

# Abbreviations that mean one thing when they name a research field. Kept short on purpose:
# an entry that is ambiguous as a field name ("os", "pl", "db", "ir", "qc") would merge
# fields that are not the same, which is worse than leaving a spelling variant unmerged.
DOMAIN_ALIASES = {
    "ai": "artificial intelligence",
    "asr": "automatic speech recognition",
    "bioinfo": "bioinformatics",
    "biostat": "biostatistics",
    "biostats": "biostatistics",
    "compbio": "computational biology",
    "cs": "computer science",
    "cv": "computer vision",
    "dl": "deep learning",
    "econ": "economics",
    "genai": "generative artificial intelligence",
    "gis": "geographic information systems",
    "hci": "human computer interaction",
    "hpc": "high performance computing",
    "hri": "human robot interaction",
    "infosec": "information security",
    "iot": "internet of things",
    "llm": "large language models",
    "llms": "large language models",
    "math": "mathematics",
    "maths": "mathematics",
    "ml": "machine learning",
    "nlp": "natural language processing",
    "nlu": "natural language understanding",
    "rl": "reinforcement learning",
    "stats": "statistics",
    "xai": "explainable artificial intelligence",
}

# Everything that is not a letter, a digit, "+" or "#" separates words ("c++" and "c#" stay
# whole; "_", "-", "/" and "." do not).
_SEPARATORS = re.compile(r"[^a-z0-9+#]+")


def _words(text: Optional[str]) -> List[str]:
    """Lower-case words of a name, accents removed, abbreviations spelled out."""
    if not text:
        return []
    decomposed = unicodedata.normalize("NFKD", str(text))
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    words: List[str] = []
    for word in _SEPARATORS.split(plain.replace("&", " and ")):
        if word:
            words.extend(DOMAIN_ALIASES.get(word, word).split())
    return words


def _singular(word: str) -> str:
    """Fold a plain English plural. Only used for equality, never shown or embedded."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def canonical_domain(text: Optional[str]) -> str:
    """The name as plain words: "ML/AI" -> "machine learning artificial intelligence"."""
    return " ".join(_words(text))


def domain_key(text: Optional[str]) -> str:
    """Equality key of a name; "" when the name has no words at all."""
    return " ".join(_singular(word) for word in _words(text))


def same_domain(a: Optional[str], b: Optional[str]) -> bool:
    """True when two names are the same field written differently. Empty names match nothing."""
    key = domain_key(a)
    return bool(key) and key == domain_key(b)
