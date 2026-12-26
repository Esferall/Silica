"""Bounded lexical topic selection for passive memory search. No model calls."""

from __future__ import annotations

from dataclasses import dataclass
import re
from collections.abc import Sequence


_WORD = re.compile(r"[a-z0-9][a-z0-9_+#-]*|[\u3400-\u9fff]+")
_QUESTION_FRAME = re.compile(
    r"(?:你们?|我们?|大家)?(?:觉得|认为|知道)|请问|怎么样|怎么办|怎么看|怎么说|有没有|如何评价|能不能"
)
_COMMON = frozenset(
    "最近 现在 今天 昨天 明天 怎么 样了 什么 那个 这个 这些 那些 咱们 我们 还有 以前 觉得 "
    "没有 是不 不是 可以 还是 一个 之前 上次 时候 问题 一下 然后 样啊 它的 的话 需要 如何 能否 多少 其实 "
    "the and or for of this that what how is to on in you can".split()
)
# Match the whole utterance. A question about a named new topic (e.g. “咖啡呢”)
# must not inherit the speaker's preceding subject just because it is short.
_FOLLOW_UP = re.compile(
    # Acknowledging an existing plan gives time or confirmation, but no new subject.
    r"(?:(?:好[的呀啊耶]?|行|可以|嗯+)[，,\s]*)?(?:那就?|就)?"
    r"(?:(?:今[晚天]|明[早天晚]|后天|周末|(?:下?周|星期)[一二三四五六日天]|到时候|什么时候|几点)"
    r"(?:早上|上午|下午|晚上)?(?:见面?|去|出发)|(?:这么|这样)定(?:了)?)"
    r"[呢了啊呀嘛吗吧呗么啦]*[？?!！…。，,\s]*$|"
    r"(?:那|这个|那个|这|所以|然后|再|后来|现在|之前|接下来|接着|最后|那件事)?"
    r"(?:然后|后来|接着|为啥|为什么|怎么(?:办|样|说|弄|解决|处理|回事|做|整)?|咋(?:办|样|弄)?|"
    r"多少(?:钱)?|多久|哪(?:里|个)|还有|结果|继续|解决|能修|能用|有用|好[了]?|行不行|有没有|怎么样了)?"
    r"[呢了啊呀嘛吗吧呗么]*[？?!！…。，,\s]*$",
)
_MAX_QUERY = 260


def _terms(text: str) -> set[str]:
    tokens: set[str] = set()
    clean = _QUESTION_FRAME.sub(" ", text[:_MAX_QUERY].casefold())
    for word in _WORD.findall(clean):
        if word.isascii():
            if len(word) > 1 or word.isnumeric():
                tokens.add(word)
        else:
            tokens.update(word[i : i + 2] for i in range(len(word) - 1))
    return tokens - _COMMON


@dataclass(frozen=True, slots=True)
class TopicLine:
    sender: str
    msg_id: str
    reply_to: str
    text: str
    mentions: tuple[str, ...] = ()


@dataclass(slots=True)
class RecallTopic:
    """Only retain evidence to validate a TTL hit. Never turn a miss into an extra search."""

    sender: str
    terms: set[str]
    anchors: set[str]
    in_topic: bool = True
    graph_ids: tuple[str, ...] = ()

    def accepts(self, lines: Sequence[TopicLine]) -> bool:
        # A new subject from this speaker still matters when someone else
        # closes the batch. Only the final speaker may receive cached hits.
        for line in lines:
            if line.sender != self.sender:
                continue
            if line.reply_to:
                self.in_topic = line.reply_to in self.anchors
            elif not _FOLLOW_UP.fullmatch(line.text):
                self.in_topic = bool(self.terms & _terms(line.text))
            if self.in_topic and line.msg_id and len(self.anchors) < 40:
                self.anchors.add(line.msg_id)
        return bool(lines) and lines[-1].sender == self.sender and self.in_topic


def recent_query(
    current: Sequence[TopicLine], history: Sequence[TopicLine], *, char_limit: int = _MAX_QUERY,
    messages: list[str] | None = None,
) -> tuple[str, RecallTopic | None]:
    """Choose context from the existing visible window; put the current utterance last."""
    if char_limit <= 0 or (not current and not history):
        return "", None
    current_ids = {line.msg_id for line in current if line.msg_id}
    candidates = [line for line in history if line.msg_id not in current_ids]
    candidates.extend(current)
    latest = candidates.pop()
    focus = latest.text[-_MAX_QUERY:]
    anchors = {latest.msg_id} if latest.msg_id else set()
    follow_up = _FOLLOW_UP.fullmatch(focus) is not None
    parent = None
    # A direct quote beats both who spoke most recently and who wrote the question.
    if latest.reply_to:
        parent = next((r for r in reversed(candidates) if r.msg_id == latest.reply_to), None)
    elif follow_up:
        targets = latest.mentions or (latest.sender,)
        parent = next(
            (r for r in reversed(candidates) if r.sender in targets and not _FOLLOW_UP.fullmatch(r.text)), None
        )

    if follow_up and parent is None:
        # Guessing from another speaker's immediately preceding message can
        # import a parallel conversation into a context-free question.
        return "", None

    # A reply may itself be a one-line follow-up. Follow only visible ancestors.
    seen: set[str] = set()
    while parent and parent.reply_to and parent.reply_to not in seen and _FOLLOW_UP.fullmatch(parent.text):
        seen.add(parent.reply_to)
        ancestor = next((r for r in reversed(candidates) if r.msg_id == parent.reply_to), None)
        if ancestor is None:
            break
        parent = ancestor

    terms = set() if follow_up else _terms(focus)
    if parent:
        terms.update(_terms(parent.text))
    ranked: list[tuple[int, int, TopicLine]] = []
    if terms:
        for idx, line in enumerate(candidates):
            if line is parent or line.text == focus:
                continue
            shared = len(terms & _terms(line.text))
            if shared:
                # Speaker identity and recency only break ties, never create a match.
                ranked.append((shared * 2 + int(line.sender == latest.sender), idx, line))
    # The old single-string search keeps its existing three supporting turns.
    # TopicGraph receives every related line that fits, in chronological order.
    ranked.sort(reverse=True)
    selected = [(candidates.index(parent), parent)] if parent else []
    legacy_count = len(selected) + 3
    selected.extend((index, line) for _, index, line in (ranked if messages is not None else ranked[:3]))
    budget = min(_MAX_QUERY, char_limit)
    query = focus[-budget:]
    remaining = budget - len(query) - 1
    texts = {focus}
    window: list[tuple[int, str]] = []
    for rank, (index, row) in enumerate(selected):
        if remaining < 2:
            break
        if row.text in texts:
            continue
        texts.add(row.text)
        part = row.text[:remaining]
        if rank < legacy_count:
            if row.msg_id:
                anchors.add(row.msg_id)
            query = part + " " + query
        if messages is not None:
            window.append((index, part))
        remaining -= len(part) + 1
    if messages is not None:
        messages.extend(part for _, part in sorted(window))
        messages.append(focus[-budget:])
    return query.strip(), RecallTopic(latest.sender, terms, anchors)
