"""semantic.py — Local embedding-backed fallback fact classifier.

Closes the recall gap of the regex cue lists: hand-written patterns cannot
cover every user domain (researchers, casual chatter, medicine, law...).
Anything the regex tier cannot categorize is scored here against short
canonical descriptions of each fact category using the SAME local embedding
model cognee already uses (fastembed / all-MiniLM-L6-v2 by default).

Properties:
    - zero API cost, fully offline, deterministic per model version
    - lazy: the model loads on first classification, never at import time
    - fail-open: any error here simply means "no extra fact", never a crash
    - tunable: CLIMEM_SEMANTIC=0 disables the tier entirely;
      CLIMEM_SEMANTIC_THRESHOLD moves the precision/recall trade-off
"""

import logging
import math
import os
import threading
import time

logger = logging.getLogger("climem.semantic")

# Sentences longer than this are truncated before embedding: facts are
# single sentences, and unbounded input is a CPU sink on the filter path.
MAX_SENTENCE_CHARS = 2000
# After a model-load/embed failure, do not retry (and re-log) on every
# sentence — a missing fastembed/model would otherwise be retried, with a
# download attempt, for every candidate sentence in every session.
FAILURE_COOLDOWN_SECONDS = 300.0

# Read config eagerly (cheap), load the model lazily (expensive).
ENABLED = os.getenv("CLIMEM_SEMANTIC", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
# Margin by which the best fact-category must beat the small-talk
# reference (cosine units). Calibrated on MiniLM-class models:
# real-world facts measured >= ~+0.06, small talk <= ~+0.07 and often
# negative. Default 0.10 biases toward precision — a missed fact is
# cheaper than junk memories injected into every future request.
# A margin lives in [-2, 2]; anything outside (or NaN/inf) is a config
# error and falls back to the default rather than silently disabling
# or force-enabling the tier.
def _parse_threshold(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        return 0.10
    if not math.isfinite(value) or not -2.0 <= value <= 2.0:
        return 0.10
    return value


THRESHOLD = _parse_threshold(os.getenv("CLIMEM_SEMANTIC_THRESHOLD", "0.10"))

MODEL_NAME = os.getenv(
    "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"
)

# Reference embedding: what ordinary small talk looks like. A sentence only
# becomes a fact if some category matches it CLEARLY better than this does.
CHITCHAT_DESCRIPTION = (
    "Just a greeting, thanks, a short remark, or a question about time or "
    "weather; ordinary chat with nothing worth remembering."
)

# Canonical descriptions per filter.py fact category. Written as typical
# sentences so the embedding space lines up with how real facts read.
CATEGORY_DESCRIPTIONS = {
    "decision": (
        "We decided to adopt one option over another; a choice was made "
        "about tools, designs, names, or direction."
    ),
    "convention": (
        "Always follow this rule, standard, naming style, or preference "
        "going forward; never do it the other way."
    ),
    "goal": (
        "My goal, plan, ambition, or intention; I want to achieve, study, "
        "learn, build, or improve something."
    ),
    "open_thread": (
        "Unfinished work: a todo, bug, blocker, pending question, or "
        "something still missing and left to do."
    ),
    "identity": (
        "What something is called: a project name, product name, title, "
        "or who someone is."
    ),
    "architecture": (
        "How the system is designed and structured: components, layers, "
        "data flow, pipelines, and workflows."
    ),
    "api": (
        "An interface boundary: endpoints, routes, requests, responses, "
        "payloads, headers, and status codes."
    ),
    "database": (
        "Data storage concerns: databases, tables, schemas, migrations, "
        "indexes, vectors, and persistence."
    ),
    "implementation": (
        "Where things live in code: files, modules, classes, functions, "
        "packages, and how they are implemented."
    ),
    "state": (
        "The current condition or status of something: what exists now, "
        "where it lives, what supports or contains what, findings and "
        "results observed so far."
    ),
}


class _CooldownError(RuntimeError):
    """Semantic tier recently failed; skip without retrying or re-logging."""


def _embed(model, text: str) -> list[float]:
    """One embedding as plain floats (no numpy dependency in this module)."""
    vector = next(iter(model.embed([text])))
    values = [float(v) for v in vector]
    if not values or not all(math.isfinite(v) for v in values):
        raise ValueError("embedding model returned an empty/non-finite vector")
    return values


def _normalized(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0:
        return [0.0] * len(values)
    return [v / norm for v in values]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class _Engine:
    """Lazy, thread-safe singleton around fastembed + cached category vectors."""

    def __init__(self) -> None:
        self._model = None
        self._cats: list[str] = []
        self._cat_vectors: list[list[float]] = []
        self._chitchat_vector: list[float] = []
        self._lock = threading.Lock()
        self._failed_until = 0.0

    def _ensure(self):
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            if time.monotonic() < self._failed_until:
                raise _CooldownError("semantic tier in failure cooldown")
            try:
                if not MODEL_NAME or not MODEL_NAME.strip():
                    raise ValueError("EMBEDDING_MODEL is empty")
                logger.info(
                    "loading embedding model %r (first use may download it)",
                    MODEL_NAME,
                )
                from fastembed import TextEmbedding

                model = TextEmbedding(model_name=MODEL_NAME)
                cats = list(CATEGORY_DESCRIPTIONS.keys())
                vectors = [
                    _normalized(_embed(model, CATEGORY_DESCRIPTIONS[c]))
                    for c in cats
                ]
                chitchat = _normalized(_embed(model, CHITCHAT_DESCRIPTION))
                dims = {len(v) for v in vectors} | {len(chitchat)}
                if len(dims) != 1:
                    raise ValueError("inconsistent embedding dimensions")
            except Exception:
                self._failed_until = (
                    time.monotonic() + FAILURE_COOLDOWN_SECONDS
                )
                raise
            # Publish only fully-built state.
            self._cats = cats
            self._cat_vectors = vectors
            self._chitchat_vector = chitchat
            self._model = model
            logger.info("semantic tier ready")

    def rank(self, sentence: str):
        """Return [(category, margin)] sorted best-first for one sentence.

        Each entry's score is the sentence's cosine to that category
        description MINUS its cosine to the small-talk reference. Only the
        sign and relative size matter: a positive margin means the
        sentence is more fact-like than small-talk-like for that category,
        and THRESHOLD decides how clearly it must win. Ties break by
        category name so results are deterministic.
        """
        self._ensure()
        query = _normalized(_embed(self._model, sentence))
        if not any(query) or len(query) != len(self._chitchat_vector):
            return []
        chitchat_score = _dot(self._chitchat_vector, query)
        ranked = [
            (cat, _dot(vector, query) - chitchat_score)
            for cat, vector in zip(self._cats, self._cat_vectors)
        ]
        ranked = [(c, s) for c, s in ranked if math.isfinite(s)]
        ranked.sort(key=lambda pair: (-pair[1], pair[0]))
        return ranked


_engine = _Engine()


def classify(sentence: str):
    """
    Classify a sentence that the regex tier could not categorize.

    Returns (category, score) when the best match clears THRESHOLD,
    otherwise None. Never raises — failures degrade to None (regex-only
    extraction continues) and are logged once per cooldown window.
    """
    if not ENABLED or not isinstance(sentence, str):
        return None
    sentence = sentence.strip()[:MAX_SENTENCE_CHARS]
    if len(sentence.split()) < 6:
        return None
    try:
        ranked = _engine.rank(sentence)
    except _CooldownError:
        return None
    except Exception as exc:  # fail-open: heuristic-only extraction continues
        logger.warning(
            "semantic tier unavailable (%s: %s); continuing with regex "
            "cues only (retry after cooldown)",
            type(exc).__name__, exc,
        )
        return None

    if not ranked:
        return None
    best_cat, best_score = ranked[0]
    threshold = THRESHOLD if math.isfinite(THRESHOLD) else 0.10
    if best_cat in CATEGORY_DESCRIPTIONS and best_score >= threshold:
        return best_cat, best_score
    return None


def warmup() -> bool:
    """Pre-load the model; used by tests/verification, safe to skip.

    Respects CLIMEM_SEMANTIC=0: a disabled tier is never loaded.
    """
    if not ENABLED:
        return False
    try:
        _engine._ensure()
        return True
    except Exception:
        return False
