"""Sends each skill/rule text that repeats within a tool report once, in the tool's `shared_contents`."""

import copy
import hashlib
import logging
from collections import Counter
from typing import Dict, Iterator, List

logger = logging.getLogger(__name__)

_TEXT_FIELDS = (("content", "content_sha256"), ("head", "head_sha256"))
_REF_COST_CHARS = 100


def _entries(tool: Dict) -> Iterator[Dict]:
    """Every rule, skill and skill-folder file of a tool: the entries that carry `content` or `head`."""
    for project in tool.get("projects") or []:
        if not isinstance(project, dict):
            continue
        for rule in project.get("rules") or []:
            if isinstance(rule, dict):
                yield rule
        for skill in project.get("skills") or []:
            if not isinstance(skill, dict):
                continue
            yield skill
            for skill_file in skill.get("files") or []:
                if isinstance(skill_file, dict):
                    yield skill_file


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _repeated_digests(tool: Dict) -> set:
    counts: Counter = Counter()
    lengths: Dict[str, int] = {}
    for entry in _entries(tool):
        for field, _ in _TEXT_FIELDS:
            text = entry.get(field)
            if isinstance(text, str) and text:
                digest = _digest(text)
                counts[digest] += 1
                lengths[digest] = len(text)
    # Shared only when it shrinks the report: each ref, plus the map entry, costs under _REF_COST_CHARS.
    return {digest for digest, count in counts.items()
            if count > 1 and (count - 1) * lengths[digest] > (count + 1) * _REF_COST_CHARS}


def has_repeated_texts(tools: List[Dict]) -> bool:
    """True when any tool repeats a skill/rule text, so its report goes with `shared_contents`."""
    return any(_repeated_digests(tool) for tool in tools if isinstance(tool, dict))


def dedup_shared_contents(tools: List[Dict]) -> List[Dict]:
    """The tools with each repeated text moved into `shared_contents`; the same list when nothing repeats."""
    try:
        if not has_repeated_texts(tools):
            return tools
        return _compact(copy.deepcopy(tools))
    except Exception as e:  # never block a report over its size optimisation
        logger.warning(f"Could not share repeated texts, sending the report as it is: {e}")
        return tools


def _compact(compact: List[Dict]) -> List[Dict]:
    for tool in compact:
        if not isinstance(tool, dict):
            continue
        repeated = _repeated_digests(tool)
        shared: Dict[str, str] = {}
        for entry in _entries(tool):
            for field, ref_field in _TEXT_FIELDS:
                text = entry.get(field)
                if isinstance(text, str) and text and _digest(text) in repeated:
                    digest = _digest(text)
                    shared[digest] = text
                    entry[ref_field] = digest
                    del entry[field]
        if shared:
            tool["shared_contents"] = shared
    return compact
