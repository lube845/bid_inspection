"""文本相似度检测（v5：shared-shingle + SequenceMatcher + merged-evidence）。

流程：结构化分块 → 字符级 3-gram 倒排精确召回 → SequenceMatcher 局部对齐
→ 相邻证据融合 → 招标文件公共内容连续扣减 → 模板化重复识别 → 证据生成。

与旧版（MinHash/LSH + 整块 Jaccard）的关键差异：

- **召回**只看两块有没有实质重叠：共享 3-gram 的绝对数量与占短块的比例，
  不受各自独有内容稀释；
- **打分**用局部对齐得到的重合比例（``local_ratio``），单条证据不再单独
  定级；组合等级由加权相似度决定；
- 招标公共内容按占比连续折算有效字数，两侧分别计算后取较小值，保证 A/B
  顺序无关；
- 同对文件、同类别的相邻证据（两侧间隔不超过 ``MERGE_GAP_CHARS``）融合成
  一条连续片段，避免同一段雷同被 400 字分块切碎。

兼容保留：``TextIndex`` 的候选召回接口、``build_text_evidences`` 的证据结构、
批次共同模板（``template.py``）与聚类所需的 chunk 元数据。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from app.analysis.base import EvidenceDraft
from app.analysis.baseline import TenderBaseline
from app.analysis.chunking import TextChunk, build_chunks
from app.analysis.sources import BlockRef
from app.analysis.template import TemplateProfile
from app.analysis.thresholds import text_thresholds
from app.core.config import settings
from app.models.enums import EvidenceType, RiskLevel
from app.utils.text import (
    compact_snippet,
    normalize,
    normalize_with_map,
    stable_hash,
)

SHINGLE_SIZE = 3
# 单条证据的最低相似字符数：太短的雷同（如「投标人盖章」）没有举证价值
MIN_MATCH_CHARS = 40
# 召回门槛：共享 3-gram 绝对数与占短块比例
MIN_SHARED_SHINGLES = 8
MIN_SHARED_RATIO = 0.08
_MIN_INFORMATIVE_SHINGLES = 8
# 命中片段落在招标文件基线里的比例达到此值即标记公共内容（权重按实际占比扣减）
TENDER_EXCLUSION_RATIO = 0.85
# 局部对齐参数
_GAP_TOLERANCE = 30
_MIN_LOCAL_RATIO = 0.65
_MIN_GROUP_BRIDGE = 8
# 局部对齐失败时的整块兜底
WHOLE_CHUNK_RATIO = 0.6
# 去重 3-gram 占比低于此值视为模板化重复文本
LOW_INFO_REPETITION = 0.5
# 相邻证据融合
_MERGE_OVERLAP_TOLERANCE = 8
# 候选与证据数量闸门
_MAX_CANDIDATE_PAIRS = 800
_MAX_MATCHES_PER_PAIR = 100
# 兼容旧调用方
_MIN_BLOCK_CONTAINMENT = 0.2
_MIN_LONG_MATCH_CHARS = 100

ALGORITHM_NAME = "shared_shingle+sequence_matcher+merged_evidence_v5"
NORMALIZATION_VERSION = "norm-v4"


@dataclass
class AlignedGroup:
    a_start: int
    a_end: int
    b_start: int
    b_end: int
    matched: int
    local_ratio: float
    blocks: list[tuple[int, int, int, int]] = field(default_factory=list)


@dataclass
class TextMatch:
    chunk_a: TextChunk
    chunk_b: TextChunk
    a_start: int
    a_end: int
    b_start: int
    b_end: int
    matched_chars: int
    # 单条证据的相似度就是局部一致度；chunk_similarity 供展示参考
    similarity: float
    local_ratio: float
    chunk_similarity: float
    effective_chars: int
    repetition: float
    low_information: bool
    excluded_by_tender: bool
    public_ratio: float
    # 合并后两侧的规范化文本
    text: str
    text_b: str
    # 合并后两侧的原文（展示与导出使用）
    original_a: str = ""
    original_b: str = ""
    localization_status: str = "local"
    # 成员证据：单条证据时只有自己；融合后保留全部成员用于定位
    members: list["TextMatch"] = field(default_factory=list)
    # 全局字符流偏移（用于相邻融合）
    a_stream_start: int = 0
    a_stream_end: int = 0
    b_stream_start: int = 0
    b_stream_end: int = 0
    # 去重阶段被本证据吸收的同内容命中数（展示为「合并重复 N 处」）
    duplicate_count: int = 0

    @property
    def intervals_a(self) -> list[tuple[int, int]]:
        return [(member.a_start, member.a_end) for member in (self.members or [self])]

    @property
    def intervals_b(self) -> list[tuple[int, int]]:
        return [(member.b_start, member.b_end) for member in (self.members or [self])]

    # ---- 兼容旧字段：历史结果与导出模板仍可能读取这些名字 ----
    @property
    def effective_similarity(self) -> float:
        return round(self.similarity * (1 - self.public_ratio), 4)

    @property
    def baseline_ratio(self) -> float:
        return self.public_ratio

    @property
    def containment(self) -> float:
        return self.chunk_similarity


class TextIndex:
    """项目级文本索引：字符级 3-gram 倒排，精确召回共享数达标的块对。

    只保存 Shingle 集合和 Chunk 引用；不同的规则快照各建一个索引，签名不会混用。
    """

    def __init__(self, rules: dict):
        self.rules = rules
        self.shingle_size = int(rules["text_shingle_size"])
        self.chunks: dict[str, TextChunk] = {}
        self.shingle_sets: dict[str, set[int]] = {}
        self._buckets: dict[int, list[str]] = defaultdict(list)

    def add_chunks(self, chunks: list[TextChunk]) -> None:
        for chunk in chunks:
            if not chunk.normalized:
                continue
            values = _shingle_set(chunk.normalized, self.shingle_size)
            self.chunks[chunk.chunk_id] = chunk
            self.shingle_sets[chunk.chunk_id] = values
            for value in values:
                self._buckets[value].append(chunk.chunk_id)

    def candidates_between(
        self,
        chunks_a: list[TextChunk],
        chunks_b: list[TextChunk],
    ) -> list[tuple[TextChunk, TextChunk, int]]:
        """按共享 3-gram 的绝对数量召回块对，从多到少截断。"""
        target_ids = {chunk.chunk_id for chunk in chunks_b}
        if not target_ids:
            return []
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for chunk in chunks_a:
            values = self.shingle_sets.get(chunk.chunk_id)
            if values is None or len(values) < _MIN_INFORMATIVE_SHINGLES:
                continue
            for value in values:
                for candidate_id in self._buckets.get(value, ()):  # 倒排精确召回
                    if candidate_id in target_ids:
                        counts[(chunk.chunk_id, candidate_id)] += 1

        ranked: list[tuple[tuple[str, str], int]] = []
        for pair, shared in counts.items():
            if shared < MIN_SHARED_SHINGLES:
                continue
            smaller = min(
                len(self.shingle_sets[pair[0]]), len(self.shingle_sets[pair[1]])
            )
            if smaller and shared / smaller < MIN_SHARED_RATIO:
                continue
            ranked.append((pair, shared))
        ranked.sort(key=lambda item: item[1], reverse=True)
        limit = int(self.rules.get("max_candidate_pairs", _MAX_CANDIDATE_PAIRS))
        return [
            (self.chunks[key[0]], self.chunks[key[1]], shared)
            for key, shared in ranked[:limit]
        ]

    def candidates_for(self, chunk_id: str) -> list[TextChunk]:
        """返回与指定块共享 3-gram 达标的其它块（模板画像使用）。"""
        values = self.shingle_sets.get(chunk_id)
        if not values or len(values) < _MIN_INFORMATIVE_SHINGLES:
            return []
        counts: dict[str, int] = defaultdict(int)
        for value in values:
            for candidate_id in self._buckets.get(value, ()):
                if candidate_id != chunk_id:
                    counts[candidate_id] += 1
        result = []
        for candidate_id, shared in counts.items():
            other = self.shingle_sets[candidate_id]
            if shared < MIN_SHARED_SHINGLES:
                continue
            smaller = min(len(values), len(other))
            if smaller and shared / smaller >= MIN_SHARED_RATIO:
                result.append(self.chunks[candidate_id])
        return result


# --------------------------------------------------------------------------- 基础度量


def _shingle_set(text: str, size: int) -> set[int]:
    if not text:
        return set()
    if len(text) < size:
        return {stable_hash(text)}
    return {stable_hash(text[i : i + size]) for i in range(len(text) - size + 1)}


def repetition_ratio(normalized: str, size: int = SHINGLE_SIZE) -> float:
    total = len(normalized) - size + 1
    if total <= 0:
        return 1.0
    return len(_shingle_set(normalized, size)) / total


def content_profile(
    text_a: str, text_b: str, size: int = SHINGLE_SIZE
) -> tuple[int, float, bool]:
    """返回 (有效字数, 重复度, 是否模板化重复文本)。

    有效字数取两侧「去重 3-gram 数」的较小值；同一句样板话复制多遍时，
    去重后信息量很小，不能凭原始字数刷出高相似度。
    """
    norm_a = normalize_with_map(text_a)[0]
    norm_b = normalize_with_map(text_b)[0]
    unique_a = len(_shingle_set(norm_a, size))
    unique_b = len(_shingle_set(norm_b, size))
    repetition = round(
        min(repetition_ratio(norm_a, size), repetition_ratio(norm_b, size)), 3
    )
    return min(unique_a, unique_b), repetition, repetition < LOW_INFO_REPETITION


def _tender_coverage(text: str, tender: TenderBaseline | None) -> float:
    if tender is None or not text:
        return 0.0
    return float(tender.coverage_ratio(text))


def _deduct_public(
    effective_chars: int,
    norm_a: str,
    norm_b: str,
    tender: TenderBaseline | None,
    exclusion_ratio: float,
) -> tuple[int, bool, float]:
    """按两侧公共占比折算有效字数；取较小值保证 A/B 顺序无关。"""
    if tender is None:
        return effective_chars, False, 0.0
    public = min(_tender_coverage(norm_a, tender), _tender_coverage(norm_b, tender))
    if public <= 0:
        return effective_chars, False, 0.0
    remaining = max(0, round(effective_chars * (1 - public)))
    return remaining, public >= exclusion_ratio, round(public, 4)


# --------------------------------------------------------------------------- 局部对齐


def _align_chunks(
    chunk_a: TextChunk, chunk_b: TextChunk, rules: dict
) -> list[AlignedGroup]:
    na, nb = chunk_a.normalized, chunk_b.normalized
    if not na or not nb:
        return []
    matcher = SequenceMatcher(None, na, nb, autojunk=False)
    blocks = [match for match in matcher.get_matching_blocks() if match.size > 0]
    if not blocks:
        return []

    groups: list[list] = []
    for match in blocks:
        if groups:
            group = groups[-1]
            last = group[-1]
            gap_ok = (
                match.a - (last.a + last.size) <= _GAP_TOLERANCE
                and match.b - (last.b + last.size) <= _GAP_TOLERANCE
            )
            # 桥接块本身要够长，否则「本项目」这类巧合会串起两段无关文本
            if gap_ok and match.size >= _MIN_GROUP_BRIDGE:
                first = group[0]
                span = max(match.a + match.size - first.a, match.b + match.size - first.b)
                matched = sum(item.size for item in group) + match.size
                if span and matched / span >= _MIN_LOCAL_RATIO:
                    group.append(match)
                    continue
        groups.append([match])

    minimum = int(rules["text_min_match_chars"])
    results: list[AlignedGroup] = []
    for group in groups:
        # 修剪组首尾的短块：边界处的巧合重合会把两侧真正不同的文字框进来
        while len(group) > 1 and group[0].size < _MIN_GROUP_BRIDGE:
            group.pop(0)
        while len(group) > 1 and group[-1].size < _MIN_GROUP_BRIDGE:
            group.pop()
        first, last = group[0], group[-1]
        a_start, a_end = first.a, last.a + last.size
        b_start, b_end = first.b, last.b + last.size
        matched = sum(item.size for item in group)
        if matched < minimum:
            continue
        span = max(a_end - a_start, b_end - b_start)
        local_ratio = matched / span if span else 0.0
        if local_ratio < _MIN_LOCAL_RATIO:
            continue
        results.append(
            AlignedGroup(
                a_start=a_start,
                a_end=a_end,
                b_start=b_start,
                b_end=b_end,
                matched=matched,
                local_ratio=local_ratio,
                blocks=[
                    (item.a, item.a + item.size, item.b, item.b + item.size)
                    for item in group
                ],
            )
        )
    return results


# --------------------------------------------------------------------------- 匹配


def _cross_type_noise(chunk_a: TextChunk, chunk_b: TextChunk, matched: int, rules: dict) -> bool:
    if chunk_a.content_type == chunk_b.content_type:
        return False
    if "general" in (chunk_a.content_type, chunk_b.content_type):
        return False
    return matched < int(rules.get("text_cross_type_guard_chars", 120))


def _make_match(
    chunk_a: TextChunk,
    chunk_b: TextChunk,
    a_start: int,
    a_end: int,
    b_start: int,
    b_end: int,
    matched: int,
    similarity: float,
    chunk_similarity: float,
    rules: dict,
    tender: TenderBaseline | None,
) -> TextMatch:
    norm_a = chunk_a.normalized[a_start:a_end]
    norm_b = chunk_b.normalized[b_start:b_end]
    shingle_size = int(rules["text_shingle_size"])
    effective, repetition, low_info = content_profile(norm_a, norm_b, shingle_size)
    effective, excluded, public = _deduct_public(
        effective,
        norm_a,
        norm_b,
        tender,
        float(rules.get("tender_exclusion_ratio", TENDER_EXCLUSION_RATIO)),
    )
    return TextMatch(
        chunk_a=chunk_a,
        chunk_b=chunk_b,
        a_start=a_start,
        a_end=a_end,
        b_start=b_start,
        b_end=b_end,
        matched_chars=matched,
        similarity=round(similarity, 4),
        local_ratio=round(similarity, 4),
        chunk_similarity=round(chunk_similarity, 4),
        effective_chars=effective,
        repetition=repetition,
        low_information=low_info,
        excluded_by_tender=excluded,
        public_ratio=public,
        text=norm_a,
        text_b=norm_b,
        original_a=_original_slice(chunk_a, a_start, a_end),
        original_b=_original_slice(chunk_b, b_start, b_end),
        a_stream_start=getattr(chunk_a, "stream_start", 0)
        + _chunk_text_offset(chunk_a, a_start),
        a_stream_end=getattr(chunk_a, "stream_start", 0)
        + _chunk_text_offset(chunk_a, a_end),
        b_stream_start=getattr(chunk_b, "stream_start", 0)
        + _chunk_text_offset(chunk_b, b_start),
        b_stream_end=getattr(chunk_b, "stream_start", 0)
        + _chunk_text_offset(chunk_b, b_end),
        localization_status="local",
    )


def _chunk_text_offset(chunk: TextChunk, norm_offset: int) -> int:
    """规范化偏移 → 块文本（chunk.text）偏移。

    ``ChunkSegment.index_map`` 记录规范化字符到 block 原文的映射；块文本由各
    segment 的原文切片以换行连接而成，这里逐段累计即可换算。

    测试里常用只带 ``normalized`` 的轻量 chunk，没有 segments 时按规范化
    偏移近似即可，不能因此让整个比对失败。
    """
    total = len(chunk.normalized)
    if norm_offset <= 0:
        return 0
    segments = getattr(chunk, "segments", None)
    if not segments:
        return min(norm_offset, total)
    if norm_offset >= total:
        return len(getattr(chunk, "text", ""))
    cursor_norm = 0
    cursor_text = 0
    for segment in segments:
        size = len(segment.normalized)
        if norm_offset < cursor_norm + size:
            local = max(0, min(norm_offset - cursor_norm, size - 1))
            if not segment.index_map:
                return cursor_text
            original = segment.index_map[local]
            return cursor_text + max(0, original - segment.start)
        cursor_norm += size
        cursor_text += len(segment.content) + 1
    return len(getattr(chunk, "text", ""))


def _original_slice(chunk: TextChunk, start: int, end: int) -> str:
    """把规范化区间直接映射回原文片段（跨 segment 时用换行连接）。"""
    if not hasattr(chunk, "_iter_original"):
        # 轻量 chunk（测试/兼容旧调用）没有原文映射，退回规范化文本切片
        return chunk.normalized[max(0, start) : max(0, end)]
    pieces = []
    for segment, orig_start, orig_end in chunk._iter_original(start, end):  # noqa: SLF001
        pieces.append(segment.block.content[orig_start:orig_end])
    return "\n".join(pieces)


def match_chunks(
    candidates: list[tuple[TextChunk, TextChunk, int]],
    tender: TenderBaseline | None = None,
    *,
    thresholds: dict | None = None,
) -> tuple[list[TextMatch], dict]:
    """对候选块对做局部对齐、公共内容扣减与证据融合。"""
    rules = text_thresholds(thresholds)
    shingle_size = int(rules["text_shingle_size"])
    minimum_block = int(rules["text_min_block_chars"])
    tender_baseline = tender if isinstance(tender, TenderBaseline) else None
    exclusion_ratio = float(rules.get("tender_exclusion_ratio", TENDER_EXCLUSION_RATIO))

    shingle_cache: dict[int, set[int]] = {}

    def set_of(chunk: TextChunk) -> set[int]:
        key = id(chunk)
        if key not in shingle_cache:
            shingle_cache[key] = _shingle_set(chunk.normalized, shingle_size)
        return shingle_cache[key]

    matches: list[TextMatch] = []
    stats = {
        "candidate_count": len(candidates),
        "local_match_count": 0,
        "result_count": 0,
        "block_level_count": 0,
        "cross_type_skipped": 0,
        "merged_group_count": 0,
    }

    for chunk_a, chunk_b, _votes in candidates:
        if len(chunk_a.normalized) < minimum_block or len(chunk_b.normalized) < minimum_block:
            continue
        set_a, set_b = set_of(chunk_a), set_of(chunk_b)
        union = set_a | set_b
        chunk_similarity = len(set_a & set_b) / len(union) if union else 0.0

        local = _align_chunks(chunk_a, chunk_b, rules)
        if local:
            for group in local:
                if _cross_type_noise(chunk_a, chunk_b, group.matched, rules):
                    stats["cross_type_skipped"] += 1
                    continue
                stats["local_match_count"] += 1
                match = _make_match(
                    chunk_a,
                    chunk_b,
                    group.a_start,
                    group.a_end,
                    group.b_start,
                    group.b_end,
                    group.matched,
                    group.local_ratio,
                    chunk_similarity,
                    rules,
                    tender_baseline,
                )
                matches.append(match)
            continue

        # 局部对齐失败时的整块兜底：两块几乎就是一个整体，却被分块边界切碎
        smaller = min(len(set_a), len(set_b))
        if smaller and len(set_a & set_b) / smaller >= WHOLE_CHUNK_RATIO:
            matched = len(set_a & set_b)
            ratio = matched / max(1, len(union))
            if matched < int(rules["text_min_match_chars"]):
                continue
            if _cross_type_noise(chunk_a, chunk_b, matched, rules):
                stats["cross_type_skipped"] += 1
                continue
            stats["block_level_count"] += 1
            match = _make_match(
                chunk_a,
                chunk_b,
                0,
                len(chunk_a.normalized),
                0,
                len(chunk_b.normalized),
                matched,
                ratio,
                chunk_similarity,
                rules,
                tender_baseline,
            )
            match.localization_status = "block_level"
            matches.append(match)

    # 相邻证据融合：同对文件、同类别、两侧间隔都不超过 MERGE_GAP_CHARS
    chunks_a = sorted(
        {id(m.chunk_a): m.chunk_a for m in matches}.values(),
        key=lambda c: getattr(c, "stream_start", 0),
    )
    chunks_b = sorted(
        {id(m.chunk_b): m.chunk_b for m in matches}.values(),
        key=lambda c: getattr(c, "stream_start", 0),
    )
    matches, merged_groups = _merge_adjacent_matches(
        matches, chunks_a, chunks_b, tender_baseline, exclusion_ratio, rules
    )
    stats["merged_group_count"] = merged_groups
    matches.sort(key=lambda m: (m.matched_chars, m.local_ratio), reverse=True)

    deduped: list[TextMatch] = []
    seen: dict[tuple[int, int], TextMatch] = {}
    for match in matches:
        # 用完整文本指纹而不是前 80 字：开头相同、结尾不同的两段证据不能误合并。
        key = (stable_hash(match.text), stable_hash(match.text_b))
        existing = seen.get(key)
        if existing is not None:
            existing.duplicate_count += 1 + match.duplicate_count
            continue
        seen[key] = match
        deduped.append(match)
    limit = int(rules.get("max_matches_per_pair", _MAX_MATCHES_PER_PAIR))
    deduped = deduped[:limit]
    stats["result_count"] = len(deduped)
    return deduped, stats


# --------------------------------------------------------------------------- 相邻证据融合


def _text_between(chunks: list[TextChunk], start: int, end: int) -> str:
    if end <= start:
        return ""
    parts: list[str] = []
    for chunk in chunks:
        chunk_start = chunk.stream_start
        chunk_end = chunk_start + len(chunk.text)
        if chunk_end <= start:
            continue
        if chunk_start >= end:
            break
        lo = max(start, chunk_start) - chunk_start
        hi = min(end, chunk_end) - chunk_start
        if lo < hi:
            parts.append(chunk.text[lo:hi])
    return "".join(parts)


def _can_merge(left: TextMatch, right: TextMatch, gap: int) -> bool:
    if getattr(left.chunk_a, "file_id", "") != getattr(right.chunk_a, "file_id", ""):
        return False
    if getattr(left.chunk_b, "file_id", "") != getattr(right.chunk_b, "file_id", ""):
        return False
    if right.b_stream_start < left.b_stream_start:
        return False
    # 只融合同类证据：公共内容与有效雷同混在一起会丢失豁免标记
    if right.excluded_by_tender != left.excluded_by_tender:
        return False
    if right.low_information != left.low_information:
        return False
    a_gap = right.a_stream_start - left.a_stream_end
    b_gap = right.b_stream_start - left.b_stream_end
    if a_gap < -_MERGE_OVERLAP_TOLERANCE or b_gap < -_MERGE_OVERLAP_TOLERANCE:
        return False
    return a_gap <= gap and b_gap <= gap


def _finalize_group(
    group: list[TextMatch],
    chunks_a: list[TextChunk],
    chunks_b: list[TextChunk],
    tender: TenderBaseline | None,
    exclusion_ratio: float,
    rules: dict,
) -> TextMatch:
    if len(group) == 1:
        return group[0]
    first = group[0]
    a_start = min(m.a_stream_start for m in group)
    a_end = max(m.a_stream_end for m in group)
    b_start = min(m.b_stream_start for m in group)
    b_end = max(m.b_stream_end for m in group)
    original_a = _text_between(chunks_a, a_start, a_end)
    original_b = _text_between(chunks_b, b_start, b_end)
    norm_a = normalize_with_map(original_a)[0]
    norm_b = normalize_with_map(original_b)[0]
    denominator = max(1, len(norm_a), len(norm_b))
    matched = min(sum(m.matched_chars for m in group), denominator)
    similarity = matched / denominator
    shingle_size = int(rules["text_shingle_size"])
    effective, repetition, low_info = content_profile(norm_a, norm_b, shingle_size)
    effective, excluded, public = _deduct_public(
        effective, norm_a, norm_b, tender, exclusion_ratio
    )
    set_a = _shingle_set(norm_a, shingle_size)
    set_b = _shingle_set(norm_b, shingle_size)
    union = set_a | set_b
    return TextMatch(
        chunk_a=first.chunk_a,
        chunk_b=first.chunk_b,
        a_start=first.a_start,
        a_end=first.a_end,
        b_start=first.b_start,
        b_end=first.b_end,
        matched_chars=matched,
        similarity=round(similarity, 4),
        local_ratio=round(similarity, 4),
        chunk_similarity=round(len(set_a & set_b) / len(union), 4) if union else 0.0,
        effective_chars=effective,
        repetition=repetition,
        low_information=low_info,
        excluded_by_tender=excluded,
        public_ratio=public,
        text=norm_a,
        text_b=norm_b,
        original_a=original_a,
        original_b=original_b,
        localization_status=first.localization_status,
        members=list(group),
        a_stream_start=a_start,
        a_stream_end=a_end,
        b_stream_start=b_start,
        b_stream_end=b_end,
    )


def _covers(outer: TextMatch, inner: TextMatch) -> bool:
    """长片段是否完整覆盖短片段（两侧区间都要被包住）。"""
    if outer is inner:
        return False
    outer_span = (outer.a_stream_end - outer.a_stream_start) + (
        outer.b_stream_end - outer.b_stream_start
    )
    inner_span = (inner.a_stream_end - inner.a_stream_start) + (
        inner.b_stream_end - inner.b_stream_start
    )
    return (
        outer_span > inner_span
        and outer.a_stream_start <= inner.a_stream_start
        and inner.a_stream_end <= outer.a_stream_end
        and outer.b_stream_start <= inner.b_stream_start
        and inner.b_stream_end <= outer.b_stream_end
    )


def _merge_adjacent_matches(
    matches: list[TextMatch],
    chunks_a: list[TextChunk],
    chunks_b: list[TextChunk],
    tender: TenderBaseline | None,
    exclusion_ratio: float,
    rules: dict,
) -> tuple[list[TextMatch], int]:
    if not matches:
        return matches, 0
    gap = int(rules.get("merge_gap_chars", settings.merge_gap_chars))
    by_pair: dict[tuple[str, str], list[TextMatch]] = defaultdict(list)
    for match in matches:
        by_pair[
            (
                getattr(match.chunk_a, "file_id", ""),
                getattr(match.chunk_b, "file_id", ""),
            )
        ].append(match)

    merged: list[TextMatch] = []
    group_count = 0
    for group_matches in by_pair.values():
        group_matches.sort(key=lambda m: (m.a_stream_start, m.b_stream_start))
        # 不能只和「上一条」比较：同一段文字的多处局部命中会交错排序，
        # 一条短命中夹在两条首尾相接的长命中之间时，按链式贪心就永远合不上。
        # 这里对每条命中尝试并入所有已存在的组，取两侧间隔最小的那个。
        groups: list[list[TextMatch]] = []
        for match in group_matches:
            best: list[TextMatch] | None = None
            best_distance: int | None = None
            for group in groups:
                left = group[-1]
                if not _can_merge(left, match, gap):
                    continue
                distance = max(
                    match.a_stream_start - left.a_stream_end,
                    match.b_stream_start - left.b_stream_end,
                )
                if best is None or best_distance is None or distance < best_distance:
                    best, best_distance = group, distance
            if best is None:
                groups.append([match])
            else:
                best.append(match)
        for group in groups:
            if len(group) > 1:
                group_count += 1
            merged.append(
                _finalize_group(
                    group, chunks_a, chunks_b, tender, exclusion_ratio, rules
                )
            )

    # 融合后的长片段如果完整覆盖了另一条短命中，后者不再单独成证据；
    # 计入 duplicate_count，既保留可解释的重复次数，也避免计数虚高。
    merged.sort(
        key=lambda m: (m.a_stream_end - m.a_stream_start)
        + (m.b_stream_end - m.b_stream_start),
        reverse=True,
    )
    retained: list[TextMatch] = []
    for match in merged:
        container = next((kept for kept in retained if _covers(kept, match)), None)
        if container is not None:
            container.duplicate_count += 1 + match.duplicate_count
            continue
        retained.append(match)
    return retained, group_count


# --------------------------------------------------------------------------- 证据


def _severity_placeholder() -> str:
    """单条文本证据不再定级；等级只属于企业组合（PairResult.text_risk）。"""
    return RiskLevel.NONE.value


_COVER_FIELD_PATTERN = re.compile(
    r"投标文件|投标人|投标单位|项目名称|工程名称|采购项目|招标编号|项目编号"
    r"|编制单位|编制人|日期|年月日|正本|副本|标段|包号|封面|投标函|目录"
)
_DATE_PATTERN = re.compile(r"[0-9０-９]{2,4}\s*[年．./-]\s*[0-9０-９]{1,2}")
_SENTENCE_END = re.compile(r"[。！？；]")
_COVER_MARKER_MIN = 3


def _cover_only(text: str) -> bool:
    """文本是否是封面/目录字段的堆砌（而非成句正文）。"""
    if not text:
        return False
    if len(_SENTENCE_END.findall(text)) >= 2:
        return False
    markers = len(set(_COVER_FIELD_PATTERN.findall(text)))
    if markers < _COVER_MARKER_MIN:
        return False
    stripped = _DATE_PATTERN.sub("", _COVER_FIELD_PATTERN.sub("", text))
    stripped = re.sub(r"[0-9０-９\s:：\-—_.．、（）()]", "", stripped)
    return len(stripped) <= 20


def _match_sources(match: TextMatch) -> tuple[dict, dict, list[dict], list[dict]]:
    """汇总成员证据的原文区间与两侧来源。"""
    members = match.members or [match]
    first_a = members[0].chunk_a.source(members[0].a_start, members[0].a_end)
    last_a = members[-1].chunk_a.source(members[-1].a_start, members[-1].a_end)
    first_b = members[0].chunk_b.source(members[0].b_start, members[0].b_end)
    last_b = members[-1].chunk_b.source(members[-1].b_start, members[-1].b_end)
    source_a = dict(first_a)
    source_b = dict(first_b)
    if last_a.get("page_index"):
        source_a["page_end"] = max(
            source_a.get("page_start") or source_a.get("page_index") or 0,
            last_a["page_index"],
        )
    if last_b.get("page_index"):
        source_b["page_end"] = max(
            source_b.get("page_start") or source_b.get("page_index") or 0,
            last_b["page_index"],
        )
    if match.original_a:
        source_a["snippet"] = compact_snippet(match.original_a, 300)
    if match.original_b:
        source_b["snippet"] = compact_snippet(match.original_b, 300)
    intervals_a: list[dict] = []
    intervals_b: list[dict] = []
    for member in members:
        intervals_a.extend(
            member.chunk_a.original_ranges(member.a_start, member.a_end)
        )
        intervals_b.extend(
            member.chunk_b.original_ranges(member.b_start, member.b_end)
        )
    return source_a, source_b, intervals_a, intervals_b


def build_text_evidences(
    matches: list[TextMatch],
    tender: set[int] | TenderBaseline | None,
    *,
    thresholds: dict | None = None,
    template: "TemplateProfile | None" = None,
) -> list[EvidenceDraft]:
    """把匹配结果转成统一的 EvidenceDraft。

    单条证据不再携带风险等级；展示与导出使用局部一致度、分块相似度、招标
    扣减比例与模板化标记。``excluded_by_tender`` / ``excluded_by_template``
    仍保留，供审核与统计口径使用。
    """
    rules = text_thresholds(thresholds)
    shingle_size = int(rules["text_shingle_size"])
    baseline = (
        tender
        if isinstance(tender, TenderBaseline)
        else (
            TenderBaseline.from_hashes(tender, shingle_size)
            if tender
            else None
        )
    )
    template_min_companies = int(rules["template_min_companies"])
    template_max_info = float(rules["template_max_informativeness"])
    template_max_chars = int(rules["template_max_chars_guard"])
    exclusion_ratio = float(
        rules.get("tender_exclusion_ratio", TENDER_EXCLUSION_RATIO)
    )
    drafts: list[EvidenceDraft] = []
    seen: dict[tuple, int] = {}

    for match in matches[: int(rules.get("max_matches_per_pair", _MAX_MATCHES_PER_PAIR))]:
        if baseline is not None:
            # 兼容旧调用：调用方可能只在生成证据时才提供招标基准，此时在
            # 这里补算公共内容占比（匹配阶段未传招标文件时 public_ratio 为 0）。
            public = min(
                baseline.coverage_ratio(match.text),
                baseline.coverage_ratio(match.text_b),
            )
            match.public_ratio = round(public, 4)
            match.excluded_by_tender = public >= exclusion_ratio
            effective, repetition, low_info = content_profile(
                match.text, match.text_b, shingle_size
            )
            match.effective_chars = max(0, round(effective * (1 - public)))
            match.repetition = repetition
            match.low_information = low_info
        source_a, source_b, intervals_a, intervals_b = _match_sources(match)
        dedup_key = (
            match.chunk_a.company_id,
            match.chunk_b.company_id,
            match.chunk_a.file_id,
            match.chunk_b.file_id,
            source_a.get("page_index"),
            source_b.get("page_index"),
            stable_hash(match.text),
            stable_hash(match.text_b),
        )
        existing = seen.get(dedup_key)
        if existing is not None:
            drafts[existing].evidence_data["merged_duplicate_count"] = (
                drafts[existing].evidence_data.get("merged_duplicate_count", 0)
                + 1
                + match.duplicate_count
            )
            continue

        # 批次共同模板：多家企业都从行业范本照抄的段落。可见但不计入相似度。
        excluded_by_template = bool(
            template is not None
            and template.is_template(
                match.chunk_a.chunk_id,
                match.chunk_b.chunk_id,
                match.matched_chars,
                min_companies=template_min_companies,
                max_informativeness=template_max_info,
                max_chars_guard=template_max_chars,
            )
        )
        template_source = "batch" if excluded_by_template else ""

        cover_only = _cover_only(match.text) and _cover_only(match.text_b)
        # 兼容旧证据字段：公共内容的原文排除范围与招标文件来源
        excluded_ranges_a: list[dict] = []
        excluded_ranges_b: list[dict] = []
        baseline_source = None
        if baseline is not None and match.public_ratio > 0:
            baseline_source = baseline.source_for(match.text)
            for member in match.members or [match]:
                for start, end in baseline.covered_ranges(member.text):
                    excluded_ranges_a.extend(
                        member.chunk_a.original_ranges(
                            member.a_start + start, member.a_start + end
                        )
                    )
                for start, end in baseline.covered_ranges(member.text_b):
                    excluded_ranges_b.extend(
                        member.chunk_b.original_ranges(
                            member.b_start + start, member.b_start + end
                        )
                    )
        summary = (
            f"{match.chunk_a.company_name}《{match.chunk_a.file_name}》"
            f"第 {source_a.get('page_index')} 页与 "
            f"{match.chunk_b.company_name}《{match.chunk_b.file_name}》"
            f"第 {source_b.get('page_index')} 页存在 {match.matched_chars} 字相似文本"
        )
        if match.localization_status != "local":
            summary += "（块级命中，未能精确定位局部片段）"

        display_text = match.original_a or source_a.get("snippet") or ""
        display_text_b = match.original_b or source_b.get("snippet") or ""
        draft = EvidenceDraft(
            evidence_type=EvidenceType.TEXT.value,
            subtype="text_similarity",
            severity=_severity_placeholder(),
            summary=summary,
            evidence_data={
                # 局部一致度：单条证据的相似度
                "similarity": match.similarity,
                "similarity_percent": round(match.similarity * 100, 1),
                "local_ratio": match.local_ratio,
                "local_similarity_percent": round(match.local_ratio * 100, 1),
                # 所在两块的整块 Jaccard，只作上下文参考
                "chunk_similarity": match.chunk_similarity,
                "matched_chars": match.matched_chars,
                "effective_chars": match.effective_chars,
                "evidence_length": len(match.text),
                "matched_text": compact_snippet(display_text, 2000),
                "matched_text_b": compact_snippet(display_text_b, 2000),
                "matched_normalized": match.text,
                "matched_normalized_b": match.text_b,
                "localization_status": match.localization_status,
                "match_intervals_a": intervals_a,
                "match_intervals_b": intervals_b,
                "match_interval_count": len(intervals_a),
                # 招标公共内容：按占比连续扣减，达到阈值时标记豁免
                "effective_similarity": match.effective_similarity,
                "containment": match.containment,
                "effective_containment": match.containment,
                "intersection_size": match.matched_chars,
                "union_size": match.matched_chars,
                "baseline_match": match.public_ratio > 0,
                "baseline_ratio": match.public_ratio,
                "block_baseline_ratio": match.public_ratio,
                "exclusion_ratio": match.public_ratio,
                "public_ratio": match.public_ratio,
                "baseline_source": baseline_source,
                "excluded_ranges_a": excluded_ranges_a,
                "excluded_ranges_b": excluded_ranges_b,
                "excluded_by_tender": match.excluded_by_tender,
                # 模板化重复文本
                "low_information": match.low_information,
                "repetition": match.repetition,
                "excluded_by_template": excluded_by_template,
                "template_source": template_source,
                "template_presence": (
                    template.presence.get(match.chunk_a.chunk_id, 1)
                    if template is not None
                    else None
                ),
                "cover_only": cover_only,
                # 结构定位（聚类与三栏定位依赖）
                "chunk_a_id": match.chunk_a.chunk_id,
                "chunk_b_id": match.chunk_b.chunk_id,
                "chunk_index_a": match.chunk_a.chunk_index,
                "chunk_index_b": match.chunk_b.chunk_index,
                "a_start": match.a_start,
                "a_end": match.a_end,
                "b_start": match.b_start,
                "b_end": match.b_end,
                "chunk_len_a": len(match.chunk_a.normalized),
                "chunk_len_b": len(match.chunk_b.normalized),
                "file_a_id": match.chunk_a.file_id,
                "file_b_id": match.chunk_b.file_id,
                "block_a_id": match.chunk_a.first_block.block_id,
                "block_b_id": match.chunk_b.first_block.block_id,
                "chapter_a": match.chunk_a.chapter,
                "chapter_b": match.chunk_b.chapter,
                "section_a": match.chunk_a.section,
                "section_b": match.chunk_b.section,
                "content_type_a": match.chunk_a.content_type,
                "content_type_b": match.chunk_b.content_type,
                # 算法可追溯
                "algorithm": ALGORITHM_NAME,
                "algorithm_version": settings.algorithm_version,
                "normalization_version": NORMALIZATION_VERSION,
                "shingle_size": shingle_size,
                "min_shared_shingles": MIN_SHARED_SHINGLES,
                "min_shared_ratio": MIN_SHARED_RATIO,
                "merge_gap_chars": int(rules.get("merge_gap_chars", settings.merge_gap_chars)),
                "merged_member_count": len(match.members or [match]),
                "merged_duplicate_count": match.duplicate_count,
            },
            source_a=source_a,
            source_b=source_b,
        )
        seen[dedup_key] = len(drafts)
        drafts.append(draft)
    return drafts


def summarize_drafts(drafts: list[EvidenceDraft]) -> tuple[float, float, int, int]:
    """组合级指标：(加权相似度, 最高相似度, 相似字符数, 有效证据条数)。

    只统计未命中招标公共内容、不是模板化重复、不是封面字段的有效证据。
    加权使用去重后的有效字数。
    """
    effective = [
        draft
        for draft in drafts
        if not draft.evidence_data.get("excluded_by_tender")
        and not draft.evidence_data.get("excluded_by_template")
        and not draft.evidence_data.get("low_information")
        and not draft.evidence_data.get("cover_only")
        and int(draft.evidence_data.get("effective_chars") or 0) > 0
    ]
    if not effective:
        return 0.0, 0.0, 0, 0
    weight = sum(int(draft.evidence_data.get("effective_chars") or 0) for draft in effective)
    weighted = (
        sum(
            float(draft.evidence_data.get("similarity") or 0)
            * int(draft.evidence_data.get("effective_chars") or 0)
            for draft in effective
        )
        / weight
        if weight
        else 0.0
    )
    max_similarity = max(float(draft.evidence_data.get("similarity") or 0) for draft in effective)
    return (
        round(weighted, 4),
        round(max_similarity, 4),
        sum(int(draft.evidence_data.get("matched_chars") or 0) for draft in effective),
        len(effective),
    )


def find_text_matches(
    blocks_a: list[BlockRef],
    blocks_b: list[BlockRef],
    tender_shingles: set[int] | TenderBaseline | None = None,
    *,
    thresholds: dict | None = None,
) -> list[TextMatch]:
    """兼容旧调用：直接传入两家企业的文本块列表。"""
    rules = text_thresholds(thresholds)
    chunks_a = build_chunks(blocks_a, rules)
    chunks_b = build_chunks(blocks_b, rules)
    index = TextIndex(rules)
    index.add_chunks(chunks_a + chunks_b)
    tender = tender_shingles if isinstance(tender_shingles, TenderBaseline) else None
    if tender is None and tender_shingles:
        tender = TenderBaseline.from_hashes(tender_shingles, int(rules["text_shingle_size"]))
    candidates = index.candidates_between(chunks_a, chunks_b)
    matches, _ = match_chunks(candidates, tender, thresholds=thresholds)
    return matches


def build_tender_baseline(
    chunks: list[TextChunk], *, thresholds: dict | None = None
) -> TenderBaseline:
    rules = text_thresholds(thresholds)
    return TenderBaseline.from_chunks(chunks, int(rules["text_shingle_size"]))


_SEMANTIC_SKIP_BLOCK_TYPES = {"heading", "title"}


def _semantic_fragment(block: BlockRef, min_chars: int):
    """构造语义召回片段；跳过标题和正文过短的块。

    短标题（如「二、售后服务与应急响应承诺」）语义向量天然接近，召回后既
    占满 ``top_k`` 又缺少举证价值，因此按规范化后的正文字符数过滤。
    """
    from app.services.semantic import SemanticFragment

    content = block.content or ""
    if not content.strip():
        return None
    block_type = str(getattr(block, "block_type", "") or "").strip().lower()
    if block_type in _SEMANTIC_SKIP_BLOCK_TYPES:
        return None
    if len(normalize(content)) < max(0, int(min_chars)):
        return None
    return SemanticFragment(
        text=content,
        source=block.source(),
        fragment_id=block.block_id,
        company_id=block.company_id,
    )


def supplement_semantic_matches(
    blocks_a: list[BlockRef],
    blocks_b: list[BlockRef],
    *,
    provider=None,
    enabled: bool | None = None,
    top_k: int | None = None,
    min_chars: int = 30,
    config: dict | None = None,
) -> list:
    """二阶段语义召回扩展点。

    默认（``SEMANTIC_ENABLED=false``）在构造任何片段或调用提供方之前直接返回，
    因此主链路没有额外遍历、没有网络请求、行为与未接入时完全一致。启用后由
    :mod:`app.services.semantic` 的注册表构造实现，返回的 ``SemanticMatch``
    带有与文本证据同构的 ``source_a`` / ``source_b``，可直接并入证据展示链路。

    只负责“召回”；是否转为证据由 :func:`build_semantic_evidences` 决定，避免
    语义命中直接改变既有文本风险口径。标题块与规范化后不足 ``min_chars``
    字的正文不参与召回。
    """
    from app.core.config import settings
    from app.services.semantic import (
        NullSemanticProvider,
        build_semantic_provider,
    )

    config = config or {}
    if enabled is None:
        enabled = config.get("semantic_enabled", settings.semantic_enabled)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return []

    limit = top_k
    if limit is None:
        limit = int(config.get("semantic_top_k") or settings.semantic_top_k or 20)
    semantic_provider = provider or build_semantic_provider(config)
    if isinstance(semantic_provider, NullSemanticProvider):
        return []

    fragments_a = [
        fragment
        for block in blocks_a
        for fragment in [_semantic_fragment(block, min_chars)]
        if fragment is not None
    ]
    fragments_b = [
        fragment
        for block in blocks_b
        for fragment in [_semantic_fragment(block, min_chars)]
        if fragment is not None
    ]
    if not fragments_a or not fragments_b:
        return []
    return semantic_provider.match(fragments_a, fragments_b, top_k=limit)


def _covered_block_pairs(
    text_matches: list[TextMatch],
) -> tuple[dict[tuple[str, str], tuple[str, str]], set[tuple[str, str]]]:
    """统计字符级文本命中真正覆盖到的块对。

    同一条文本命中可能跨越一个 chunk 里的多个块（块被合并进 chunk 后
    ``block_ids`` 包含整块的所有块），不能直接把 ``chunk.block_ids`` 做笛卡尔
    积——那样会把同一 chunk 里相邻但独立的洗稿段落也当成已覆盖。这里按每条
    命中（含融合后的 members）的原始区间映射回实际块，记录两侧命中的规范化
    文本；只有拿不到区间信息的轻量测试替身才退回 block_ids 全配对。

    Returns ``(precise, fallback)``：
    - ``precise[(block_a, block_b)] = (matched_a, matched_b)``（多条命中拼接）；
    - ``fallback`` 是没有区间/分段信息时按 block_ids 全配对得到的集合。
    """
    precise_parts: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
    fallback: set[tuple[str, str]] = set()
    for text_match in text_matches:
        members = getattr(text_match, "members", None) or [text_match]
        for member in members:
            chunk_a = getattr(member, "chunk_a", None)
            chunk_b = getattr(member, "chunk_b", None)
            if chunk_a is None or chunk_b is None:
                continue
            ranges_a = _matched_block_ranges(chunk_a, member, "a")
            ranges_b = _matched_block_ranges(chunk_b, member, "b")
            if ranges_a is None or ranges_b is None:
                for block_a in getattr(chunk_a, "block_ids", ()) or ():
                    for block_b in getattr(chunk_b, "block_ids", ()) or ():
                        fallback.add((str(block_a), str(block_b)))
                continue
            for block_a, text_a in ranges_a.items():
                for block_b, text_b in ranges_b.items():
                    if not text_a or not text_b:
                        continue
                    pair = (str(block_a), str(block_b))
                    parts = precise_parts.setdefault(pair, ([], []))
                    parts[0].append(text_a)
                    parts[1].append(text_b)
    precise = {
        pair: ("".join(a_parts), "".join(b_parts))
        for pair, (a_parts, b_parts) in precise_parts.items()
    }
    return precise, fallback


def _matched_block_ranges(
    chunk, member: TextMatch, side: str
) -> dict[str, str] | None:
    """把一条文本命中在 chunk 内的区间映射到块 id -> 命中文本。

    拿不到区间/原始映射（例如只有 ``block_ids`` 的测试替身）时返回 ``None``。
    """
    start = getattr(member, f"{side}_start", None)
    end = getattr(member, f"{side}_end", None)
    if start is None or end is None or not hasattr(chunk, "_iter_original"):
        return None
    segments = getattr(chunk, "segments", None)
    if not segments:
        return None
    parts: dict[str, list[str]] = {}
    ordered: list[str] = []
    for segment, orig_start, orig_end in chunk._iter_original(int(start), int(end)):
        block = getattr(segment, "block", None)
        if block is None:
            return None
        block_id = str(getattr(block, "block_id", "") or "")
        if not block_id:
            continue
        raw = (block.content or "")[orig_start:orig_end]
        piece = normalize(raw)
        if not piece:
            continue
        if block_id not in parts:
            ordered.append(block_id)
        parts.setdefault(block_id, []).append(piece)
    return {block_id: "".join(parts[block_id]) for block_id in ordered}


def _semantic_coverage_ratio(fragment_text: str, matched_text: str) -> float:
    """语义片段有多少比例已被字符级文本命中覆盖。

    ``fragment_text`` 是完整块正文，``matched_text`` 是同一块内文本命中实际
    覆盖的片段。两者规范化后用最长公共子序列估算覆盖率；相同段落接近 1，
    同一 chunk 内相邻的独立改写段落则接近 0。
    """
    fragment = normalize(fragment_text or "")
    matched = normalize(matched_text or "")
    if not fragment or not matched:
        return 0.0
    if fragment in matched:
        return 1.0
    if matched in fragment:
        return len(matched) / len(fragment)
    matcher = SequenceMatcher(None, fragment, matched, autojunk=False)
    common = sum(block.size for block in matcher.get_matching_blocks())
    return common / len(fragment)


def _semantic_covered_by_text(
    key: tuple[str, str],
    text_a: str | None,
    text_b: str | None,
    covered: dict[tuple[str, str], tuple[str, str]],
    *,
    threshold: float = 0.5,
) -> bool:
    """判断语义命中的这一对块是否已被文本相似度实质覆盖。"""
    matched = covered.get(key)
    if matched is None:
        return False
    matched_a, matched_b = matched
    # 没有语义命中文本时只能保守按块对跳过，兼容既有语义提供方。
    if not text_a or not text_b:
        return True
    ratio_a = _semantic_coverage_ratio(text_a, matched_a)
    ratio_b = _semantic_coverage_ratio(text_b, matched_b)
    return ratio_a >= threshold and ratio_b >= threshold


def build_semantic_evidences(
    semantic_matches: list,
    text_matches: list[TextMatch],
    *,
    thresholds: dict | None = None,
) -> list[EvidenceDraft]:
    """把语义命中转成与文本证据同构的 ``EvidenceDraft``。

    - 同一对文本块已被字符级 ``text_similarity`` 命中时跳过，避免同一段文字
      在结果里出现两次；
    - 字段沿用三栏查看器 / Excel / Word / PDF 报告读取的 ``matched_text``、
      ``source_a`` / ``source_b``、``local_similarity_percent`` 等标准字段，
      并额外带上可解释的 ``semantic_score`` / ``semantic_reason``。
    """
    rules = text_thresholds(thresholds)
    limit = int(rules.get("max_matches_per_pair", _MAX_MATCHES_PER_PAIR))

    covered, fallback_covered = _covered_block_pairs(text_matches)

    drafts: list[EvidenceDraft] = []
    seen: set[tuple[str, str]] = set()
    for match in semantic_matches[:limit]:
        fragment_a = getattr(match, "fragment_a", None)
        fragment_b = getattr(match, "fragment_b", None)
        if fragment_a is None or fragment_b is None:
            continue
        block_a = fragment_a.fragment_id or str(fragment_a.source.get("block_id") or "")
        block_b = fragment_b.fragment_id or str(fragment_b.source.get("block_id") or "")
        if not block_a or not block_b:
            continue
        source_a = dict(fragment_a.source or {})
        source_b = dict(fragment_b.source or {})
        text_a = match.text_a or fragment_a.text or ""
        text_b = match.text_b or fragment_b.text or ""
        if not text_a.strip() or not text_b.strip():
            continue
        key = (block_a, block_b)
        if key in fallback_covered or key in seen:
            continue
        if _semantic_covered_by_text(key, text_a, text_b, covered):
            continue
        seen.add(key)

        score = max(0.0, min(1.0, float(match.score)))
        percent = round(score * 100, 1)
        matched_chars = min(len(text_a.strip()), len(text_b.strip()))
        evidence_data = {
            **match.as_evidence_data(),
            # 语义分数同时写入通用相似度字段，报告无需感知来源即可展示
            "similarity": round(score, 4),
            "similarity_percent": percent,
            "local_ratio": round(score, 4),
            "local_similarity_percent": percent,
            "chunk_similarity": round(score, 4),
            "matched_chars": matched_chars,
            "effective_chars": matched_chars,
            "evidence_length": max(len(text_a), len(text_b)),
            "matched_text": compact_snippet(text_a, 2000),
            "matched_text_b": compact_snippet(text_b, 2000),
            "matched_normalized": text_a,
            "matched_normalized_b": text_b,
            "localization_status": "block",
            "match_intervals_a": [],
            "match_intervals_b": [],
            "match_interval_count": 0,
            "baseline_match": False,
            "baseline_ratio": 0.0,
            "public_ratio": 0.0,
            "excluded_by_tender": False,
            "excluded_by_template": False,
            "low_information": False,
            "repetition": 0.0,
            "cover_only": False,
            "block_a_id": block_a,
            "block_b_id": block_b,
            "file_a_id": source_a.get("file_id"),
            "file_b_id": source_b.get("file_id"),
            "page_a_index": source_a.get("page_index"),
            "page_b_index": source_b.get("page_index"),
            "algorithm": "external_embedding_cosine",
            "algorithm_version": settings.algorithm_version,
        }
        summary = (
            f"{source_a.get('company_name', '')}《{source_a.get('file_name', '')}》"
            f"第 {source_a.get('page_index', '')} 页与 "
            f"{source_b.get('company_name', '')}《{source_b.get('file_name', '')}》"
            f"第 {source_b.get('page_index', '')} 页存在语义相似内容"
            f"（余弦相似度 {percent}%）"
        )
        drafts.append(
            EvidenceDraft(
                evidence_type=EvidenceType.TEXT.value,
                subtype="semantic_similarity",
                severity=_severity_placeholder(),
                summary=summary,
                evidence_data=evidence_data,
                source_a=source_a,
                source_b=source_b,
            )
        )
    return drafts
