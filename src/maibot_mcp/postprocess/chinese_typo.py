"""1:1 port of MaiBot built-in chinese_typo plugin (rule/dictionary typos + keyword reactions)."""

from __future__ import annotations

from collections import defaultdict
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional, Sequence, Tuple

from pypinyin import Style, pinyin

import itertools
import jieba
import logging
import math
import os
import random
import re

from maibot_mcp.core.config import KeywordReactionRule, TypoConfig

logger = logging.getLogger("postprocess.chinese_typo")
_data_lock = Lock()

_PROTECTED_PATTERNS = (
    re.compile(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)"),
    re.compile(r"(?<!~)(~{3,})(?!~)[\s\S]*?(?<!~)\1(?!~)"),
    re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|《[^》]*》|"(?:\\.|[^"\\])*"'),
    re.compile(r"(?<!\w)'[^'\n]+'(?!\w)"),
    re.compile(r"(?:https?://|www\.)[^\s<>\"'`，。！？；、）】]+", re.IGNORECASE),
    re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|@[\w.-]+"),
    re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|\.{1,2}[\\/]|/)[^\s<>\"'`，。！？；、）】]+"),
    re.compile(r"(?:[\w.-]+[\\/])+[\w.-]+"),
)


class ChineseTypoGenerator:
    """1:1 port of MaiBot ChineseTypoGenerator based on pinyin homophones and jieba char frequency."""

    def __init__(
        self,
        error_rate: float = 0.01,
        min_freq: int = 9,
        tone_error_rate: float = 0.1,
        word_replace_rate: float = 0.006,
        max_freq_diff: int = 200,
    ) -> None:
        self.error_rate = error_rate
        self.min_freq = min_freq
        self.tone_error_rate = tone_error_rate
        self.word_replace_rate = word_replace_rate
        self.max_freq_diff = max_freq_diff
        with _data_lock:
            self.pinyin_dict = self._create_pinyin_dict()
            self.char_frequency = self._load_or_create_char_frequency()

    @staticmethod
    @cache
    def _load_or_create_char_frequency() -> Dict[str, float]:
        char_freq: Dict[str, int] = defaultdict(int)
        dict_path = os.path.join(os.path.dirname(jieba.__file__), "dict.txt")
        with open(dict_path, encoding="utf-8") as stream:
            for line in stream:
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                word, freq = parts[0], int(parts[1])
                for char in word:
                    if ChineseTypoGenerator._is_chinese_char(char):
                        char_freq[char] += freq
        max_freq = max(char_freq.values()) if char_freq else 1
        return {char: freq / max_freq * 1000.0 for char, freq in char_freq.items()}

    @staticmethod
    @cache
    def _create_pinyin_dict() -> Dict[str, List[str]]:
        pinyin_dict: Dict[str, List[str]] = defaultdict(list)
        for code in range(0x4E00, 0x9FFF):
            char = chr(code)
            try:
                py = pinyin(char, style=Style.TONE3)[0][0]
                pinyin_dict[py].append(char)
            except Exception:
                continue
        return dict(pinyin_dict)

    @staticmethod
    @cache
    def _load_word_frequencies() -> Dict[str, float]:
        dict_path = os.path.join(os.path.dirname(jieba.__file__), "dict.txt")
        valid_words: Dict[str, float] = {}
        with open(dict_path, encoding="utf-8") as stream:
            for line in stream:
                parts = line.strip().split()
                if len(parts) >= 2:
                    valid_words[parts[0]] = float(parts[1])
        return valid_words

    @staticmethod
    def _is_chinese_char(char: str) -> bool:
        return "\u4e00" <= char <= "\u9fff"

    @staticmethod
    def _get_similar_tone_pinyin(py: str, rng: random.Random) -> str:
        if not py:
            return py
        if not py[-1].isdigit():
            return f"{py}1"
        base = py[:-1]
        tone = int(py[-1])
        if tone not in (1, 2, 3, 4):
            return base + str(rng.choice([1, 2, 3, 4]))
        possible = [1, 2, 3, 4]
        possible.remove(tone)
        return base + str(rng.choice(possible))

    def _calculate_replacement_probability(self, orig_freq: float, target_freq: float) -> float:
        if target_freq > orig_freq:
            return 1.0
        freq_diff = orig_freq - target_freq
        if freq_diff > self.max_freq_diff:
            return 0.0
        return math.exp(-3.0 * freq_diff / self.max_freq_diff)

    def _get_similar_frequency_chars(
        self,
        char: str,
        py: str,
        rng: random.Random,
        num_candidates: int = 5,
    ) -> Optional[List[str]]:
        homophones: List[str] = []
        if rng.random() < self.tone_error_rate:
            wrong_tone_py = self._get_similar_tone_pinyin(py, rng)
            homophones.extend(self.pinyin_dict.get(wrong_tone_py, []))
        homophones.extend(self.pinyin_dict.get(py, []))
        if not homophones:
            return None
        orig_freq = self.char_frequency.get(char, 0.0)
        freq_diff = [
            (h, self.char_frequency.get(h, 0.0))
            for h in homophones
            if h != char and self.char_frequency.get(h, 0.0) >= self.min_freq
        ]
        if not freq_diff:
            return None
        candidates_with_prob: List[Tuple[str, float]] = []
        for h, freq in freq_diff:
            prob = self._calculate_replacement_probability(orig_freq, freq)
            if prob > 0.0:
                candidates_with_prob.append((h, prob))
        if not candidates_with_prob:
            return None
        candidates_with_prob.sort(key=lambda item: item[1], reverse=True)
        return [c for c, _ in candidates_with_prob[:num_candidates]]

    @staticmethod
    def _get_word_pinyin(word: str) -> List[str]:
        return [py[0] for py in pinyin(word, style=Style.TONE3)]

    def _get_word_homophones(self, word: str) -> List[str]:
        if len(word) <= 1 or len(word) > 4:
            return []
        word_pinyin = self._get_word_pinyin(word)
        candidates: List[List[str]] = []
        for py in word_pinyin:
            chars = self.pinyin_dict.get(py, [])
            if not chars:
                return []
            candidates.append(chars)
        with _data_lock:
            valid_words = self._load_word_frequencies()
        original_word_freq = valid_words.get(word, 0.0)
        min_word_freq = original_word_freq * 0.1
        homophones: List[Tuple[str, float]] = []
        for combo in itertools.product(*candidates):
            new_word = "".join(combo)
            if new_word == word:
                continue
            new_word_freq = valid_words.get(new_word, 0.0)
            if new_word_freq <= 0.0 or new_word_freq < min_word_freq:
                continue
            char_avg_freq = sum(self.char_frequency.get(c, 0.0) for c in new_word) / len(new_word)
            combined_score = new_word_freq * 0.7 + char_avg_freq * 0.3
            if combined_score >= self.min_freq:
                homophones.append((new_word, combined_score))
        homophones.sort(key=lambda item: item[1], reverse=True)
        return [w for w, _ in homophones[:5]]

    def create_typo_sentence(
        self,
        sentence: str,
        *,
        rng: Optional[random.Random] = None,
    ) -> Tuple[str, Optional[str]]:
        picker = rng if rng is not None else random
        result: List[str] = []
        word_typos: List[Tuple[str, str]] = []
        char_typos: List[Tuple[str, str]] = []

        words = list(jieba.cut(sentence))
        for word in words:
            if all(not self._is_chinese_char(c) for c in word):
                result.append(word)
                continue
            word_pinyin = self._get_word_pinyin(word)
            if len(word) > 1 and picker.random() < self.word_replace_rate:
                word_homophones = self._get_word_homophones(word)
                if word_homophones:
                    typo_word = picker.choice(word_homophones)
                    result.append(typo_word)
                    word_typos.append((typo_word, word))
                    continue
            if len(word) == 1:
                char = word
                py = word_pinyin[0]
                if picker.random() < self.error_rate:
                    similar_chars = self._get_similar_frequency_chars(char, py, picker)
                    if similar_chars:
                        typo_char = picker.choice(similar_chars)
                        replace_prob = self._calculate_replacement_probability(
                            self.char_frequency.get(char, 0.0),
                            self.char_frequency.get(typo_char, 0.0),
                        )
                        if picker.random() < replace_prob:
                            result.append(typo_char)
                            char_typos.append((typo_char, char))
                            continue
                result.append(char)
            else:
                word_result: List[str] = []
                for char, py in zip(word, word_pinyin, strict=False):
                    word_error_rate = self.error_rate * (0.7 ** (len(word) - 1))
                    if picker.random() < word_error_rate:
                        similar_chars = self._get_similar_frequency_chars(char, py, picker)
                        if similar_chars:
                            typo_char = picker.choice(similar_chars)
                            replace_prob = self._calculate_replacement_probability(
                                self.char_frequency.get(char, 0.0),
                                self.char_frequency.get(typo_char, 0.0),
                            )
                            if picker.random() < replace_prob:
                                word_result.append(typo_char)
                                char_typos.append((typo_char, char))
                                continue
                    word_result.append(char)
                result.append("".join(word_result))

        correction: Optional[str] = None
        if picker.random() < 0.5:
            if word_typos:
                _, correction = picker.choice(word_typos)
            elif char_typos:
                _, correction = picker.choice(char_typos)
        return "".join(result), correction


@cache
def _load_dictionary_words() -> Dict[str, Dict[str, List[str]]]:
    words: Dict[str, Dict[str, List[str]]] = {}
    path = Path(__file__).with_name("typo_words.tsv")
    if not path.is_file():
        return words
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#") or "\t" not in line:
                continue
            original, replacement = line.rstrip("\n").split("\t", 1)
            if original and replacement:
                words.setdefault(original[0], {}).setdefault(original, []).append(replacement)
    return words


def create_dictionary_typo(
    segments: Sequence[Tuple[str, str]],
    probability: float,
    *,
    rng: Optional[random.Random] = None,
) -> Optional[Tuple[int, str, str]]:
    """1:1 port of MaiBot dictionary_typo.create_dictionary_typo."""
    picker = rng if rng is not None else random
    if not segments or probability <= 0.0 or picker.random() >= probability:
        return None
    text = "".join(sentence + separator for sentence, separator in segments)
    protected = [match.span() for pattern in _PROTECTED_PATTERNS for match in pattern.finditer(text)]
    words = _load_dictionary_words()
    candidates: List[Tuple[int, int, int, str, List[str]]] = []
    offset = 0
    for index, (sentence, separator) in enumerate(segments):
        tokens = list(jieba.tokenize(sentence))
        ends = {end for _, _, end in tokens}
        for _, start, _ in tokens:
            for original, variants in words.get(sentence[start], {}).items():
                end = start + len(original)
                if end not in ends or not sentence.startswith(original, start):
                    continue
                if any(offset + start < right and offset + end > left for left, right in protected):
                    continue
                before = text[offset + start - 1] if offset + start else ""
                after = text[offset + end : offset + end + 1]
                allowed = [
                    variant
                    for variant in variants
                    if not (before == variant[0] != original[0] or after == variant[-1] != original[-1])
                ]
                if allowed:
                    candidates.append((index, start, end, original, allowed))
        offset += len(sentence) + len(separator)
    if not candidates:
        return None
    index, start, end, original, variants = picker.choice(candidates)
    sentence = segments[index][0]
    return index, sentence[:start] + picker.choice(variants) + sentence[end:], original


def apply_typos_to_pairs(
    segments: Sequence[Tuple[str, str]],
    config: TypoConfig,
    *,
    rng: Optional[random.Random] = None,
) -> List[Tuple[str, str, bool, bool]]:
    """1:1 port of MaiBot chinese_typo.plugin.apply_typos.

    Returns tuples of `(text, separator, quote_previous, is_correction)`.
    """
    if not config.enabled or not segments:
        return [(text, sep, False, False) for text, sep in segments]
    picker = rng if rng is not None else random
    rule_generator: Optional[ChineseTypoGenerator] = None
    dictionary_edit: Optional[Tuple[int, str, str]] = None
    if config.mode == "dictionary":
        dictionary_edit = create_dictionary_typo(segments, config.dictionary_probability, rng=picker)
    else:
        rule_generator = ChineseTypoGenerator(
            error_rate=config.error_rate,
            min_freq=config.min_freq,
            tone_error_rate=config.tone_error_rate,
            word_replace_rate=config.word_replace_rate,
        )
    output: List[Tuple[str, str, bool, bool]] = []
    for index, (original, separator) in enumerate(segments):
        text = original
        correction: Optional[str] = None
        if rule_generator is not None:
            text, correction = rule_generator.create_typo_sentence(original, rng=picker)
            if correction and picker.random() >= 0.5:
                text, correction = original, None
        elif dictionary_edit is not None and dictionary_edit[0] == index:
            _, text, original_word = dictionary_edit
            if picker.random() < (1.0 / 3.0):
                correction = original_word
        output.append((text, separator, False, False))
        if correction:
            quote_prev = config.enable_correction_quote and picker.random() < config.correction_quote_probability
            output.append((correction, "", quote_prev, True))
    return output


def _replace_capture_groups(reaction: str, match: re.Match[str]) -> str:
    for group_name, group_value in match.groupdict().items():
        reaction = reaction.replace(f"[{group_name}]", group_value or "")
    return reaction


def match_keyword_reactions(text: str, rules: Sequence[KeywordReactionRule]) -> List[str]:
    """1:1 port of MaiBot keyword_reaction.match_reactions (keywords before regex)."""
    reactions: List[str] = []
    for rule in rules:
        if not rule.enabled:
            continue
        reaction = rule.reaction.strip()
        if not reaction:
            continue
        keywords = [kw.strip() for kw in rule.keywords if kw.strip()]
        if keywords and any(kw in text for kw in keywords):
            reactions.append(reaction)
            continue
        for pattern in rule.regex:
            if not pattern.strip():
                continue
            try:
                match = re.search(pattern, text)
            except re.error:
                continue
            if match is not None:
                reactions.append(_replace_capture_groups(reaction, match))
                break
    return reactions


def build_keyword_reaction_prompt(text: str, rules: Sequence[KeywordReactionRule]) -> str:
    """1:1 port of MaiBot keyword_reaction.build_reaction_prompt."""
    reactions = match_keyword_reactions(text, rules)
    if not reactions:
        return ""
    lines = "\n".join(f"- {item}" for item in reactions)
    return f"【关键词反应】\n最新消息命中了预设反应规则，请在回复时优先参考以下要求：\n{lines}"
