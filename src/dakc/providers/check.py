"""The claim check: is each extracted claim supported by the text it cites?

An extractor (an LLM above all) can state more than its source does: a qualifier dropped,
a quotation turned into a fact, a name the passage never gives. It can also cite fewer
sentences than a claim needs, when "it" or "the Court" is resolved from a sentence it did
not list. The check scores each claim with a fact-checking model, in up to three steps:

1. against the sentences the claim cites (and the passage's heading path): supported, kept;
2. if not, against the whole passage: not supported there either, the claim is rejected;
3. supported by the passage but not by its sentences: the one other sentence that, added,
   makes them support it (the nearest, if several do) joins its evidence; else the whole passage.

The model is MiniCheck (Tang, Laban and Durrett, EMNLP 2024), which matches GPT-4 on the
LLM-AggreFact benchmark at a fraction of the cost and runs locally on a CPU or a GPU (Apple
silicon included). It needs the ``check`` extra: ``pip install 'dakc[check]'``.

The compiler runs the check after extraction and caches its verdicts by passage, heading,
claims and checker, so a build pays for a passage once; turning the check on or off
re-checks passages without extracting them again.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Protocol

from dakc.claims import ExtractedClaim
from dakc.parsing import split_sentences
from dakc.providers.llm import ProviderError

# name in [check] -> Hugging Face checkpoint
MODELS = {"minicheck-flan-t5-large": "lytang/MiniCheck-Flan-T5-Large"}
DEVICES = ("auto", "cpu", "mps", "cuda")


class SupportScorer(Protocol):
    fingerprint: str

    def score(self, pairs: list[tuple[str, str]]) -> list[float]:
        """For each (document, claim), the probability that the document supports the claim."""
        ...


@dataclass(frozen=True)
class CheckSettings:
    model: str = "minicheck-flan-t5-large"
    threshold: float = 0.5
    device: str = "auto"
    batch_size: int = 8

    def __post_init__(self):
        if self.model not in MODELS:
            raise ValueError(f"[check] model must be one of {', '.join(sorted(MODELS))}, not {self.model!r}")
        if not 0.0 < self.threshold < 1.0:
            raise ValueError(f"[check] threshold must be between 0 and 1, not {self.threshold!r}")
        if self.device not in DEVICES:
            raise ValueError(f"[check] device must be one of {', '.join(DEVICES)}, not {self.device!r}")
        if not 1 <= self.batch_size <= 256:
            raise ValueError(f"[check] batch_size must be between 1 and 256, not {self.batch_size!r}")

    @classmethod
    def from_config(cls, table: dict[str, Any]) -> CheckSettings:
        unknown = set(table) - {"model", "threshold", "device", "batch_size"}
        if unknown:
            raise ValueError(f"[check] has unknown keys: {', '.join(sorted(unknown))}")
        return cls(**table)


class MiniCheckScorer:
    """MiniCheck-Flan-T5-Large through Hugging Face transformers, as in the authors' code
    (github.com/Liyan06/MiniCheck): the input is "predict: " + document + EOS + claim; the
    support probability is the softmax over the first decoder step's logits of token ids
    3 (unsupported) and 209 (supported). Loaded on first use; one batch at a time."""

    def __init__(self, model: str = "minicheck-flan-t5-large", device: str = "auto", batch_size: int = 8):
        self.checkpoint, self.device, self.batch_size = MODELS[model], device, batch_size
        self.fingerprint = f"minicheck/1:{model}"
        self._lock = threading.Lock()
        self._model = self._tok = self._torch = None

    def _load(self) -> None:
        try:
            import torch
            from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        except ImportError as exc:
            raise ProviderError("the claim check needs the 'check' extra: pip install 'dakc[check]'") from exc
        device = self.device
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
        self._tok = AutoTokenizer.from_pretrained(self.checkpoint)
        self._model = AutoModelForSeq2SeqLM.from_pretrained(self.checkpoint, use_safetensors=True).to(device).eval()
        self._torch, self.device = torch, device

    def score(self, pairs: list[tuple[str, str]]) -> list[float]:
        with self._lock:
            if self._model is None:
                self._load()
            torch, tok, out = self._torch, self._tok, []
            for i in range(0, len(pairs), self.batch_size):
                texts = ["predict: " + tok.eos_token.join([d, c]) for d, c in pairs[i:i + self.batch_size]]
                enc = tok(texts, max_length=2048, truncation=True, padding=True, return_tensors="pt").to(self.device)
                start = torch.zeros((len(texts), 1), dtype=torch.long, device=self.device)
                with torch.no_grad():
                    logits = self._model(**enc, decoder_input_ids=start).logits.squeeze(1)
                out += torch.softmax(logits[:, [3, 209]].float(), dim=-1)[:, 1].tolist()
            return out


@dataclass(frozen=True)
class Verdict:
    evidence: tuple[int, ...] | None  # None: the passage does not support the claim
    widened: bool = False  # sentences were added to the claim's evidence


class ClaimChecker:
    """Checks the claims of one passage (see the module docstring)."""

    def __init__(self, scorer: SupportScorer, threshold: float = 0.5):
        self.scorer, self.threshold = scorer, threshold
        self.fingerprint = f"check/1:{scorer.fingerprint}:{threshold}"

    def check(self, passage_text: str, heading: str, claims: list[ExtractedClaim]) -> list[Verdict]:
        if not claims:
            return []
        sents = split_sentences(passage_text)
        prefix = f"{heading}\n" if heading else ""

        def doc(idx) -> str:
            return prefix + " ".join(sents[i] for i in sorted(idx))

        everything = tuple(range(len(sents)))
        cited = [tuple(i for i in c.evidence if 0 <= i < len(sents)) or everything for c in claims]
        ok = self._supported([(doc(e), c.text) for e, c in zip(cited, claims)])
        verdicts: list[Verdict | None] = [Verdict(e) if k else None for e, k in zip(cited, ok)]
        todo = [i for i, v in enumerate(verdicts) if v is None and cited[i] != everything]
        for i, k in zip(todo, self._supported([(doc(everything), claims[i].text) for i in todo])):
            if not k:
                verdicts[i] = Verdict(None)
        for i, v in enumerate(verdicts):
            if v is None and cited[i] == everything:
                verdicts[i] = Verdict(None)
        # Supported by the passage, not by the sentences cited. Usually one sentence is
        # missing (the one that names "he" or "the Court"), wherever it is in the passage:
        # try each other sentence added alone, in one batch, and keep the nearest that
        # works (an earlier one on a tie). Otherwise the claim cites the whole passage.
        tries = [(i, j) for i, v in enumerate(verdicts) if v is None for j in everything if j not in cited[i]]
        found: dict[int, int] = {}
        ok = self._supported([(doc((*cited[i], j)), claims[i].text) for i, j in tries])
        for (i, j), k in zip(tries, ok):
            near = min(abs(j - c) for c in cited[i])
            if k and (i not in found or (near, j) < (min(abs(found[i] - c) for c in cited[i]), found[i])):
                found[i] = j
        return [v if v is not None
                else Verdict(tuple(sorted((*cited[i], found[i]))) if i in found else everything, widened=True)
                for i, v in enumerate(verdicts)]

    def _supported(self, pairs: list[tuple[str, str]]) -> list[bool]:
        return [s > self.threshold for s in self.scorer.score(pairs)] if pairs else []


def make_checker(table: dict[str, Any]) -> ClaimChecker:
    s = CheckSettings.from_config(table)
    return ClaimChecker(MiniCheckScorer(s.model, s.device, s.batch_size), s.threshold)
