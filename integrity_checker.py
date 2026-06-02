"""
完整性检查
==========

文档完整性:
1) 时间戳层面(只核对"核心段",重叠段不参与,避免误报):
   - 各章核心段时间戳合集 == 原始字幕时间戳集合(无遗漏、无新增)
   - 核心段内部、跨章均按时间顺序
2) 译文层面:
   - 英文字幕情况下,每章必须有非空【中文译文】
   - 译文不含 [翻译失败] / [翻译缺失] 标记
   - 译文长度合理(中文字符 / 英文单词 在 0.6 ~ 3.0 之间)
3) 句尾标点软警告(改动 5):
   - 检查每章核心段第一段是否大写开头、上一章核心段最后一段是否以句末标点结束
   - 不通过只给"警告",不判定整体失败(因为字幕标点本身常常是错的,仅供人工留意)

视频完整性(适配重叠):
- 因为相邻切片各向中间延伸 overlap 秒,预期切片合计时长 = 原视频 + (段数-1) * 2 * overlap
- 相邻切片预期是"重叠"而非"间隙",检查重叠量是否在合理范围
- 第一段应从 ~0 开始
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from chapter_splitter import (
    ChapterFile,
    read_chapter_translation,
    read_chapter_english_word_count,
    read_core_timestamps,
    read_core_first_last_text,
)
from subtitle_parser import parse_subtitle_file
from video_splitter import VideoSegment, get_video_duration
from ai_client import _ts_to_seconds


# 翻译失败标记
TRANSLATION_FAILURE_MARKERS = ["[翻译失败", "[翻译缺失]", "翻译失败", "翻译缺失"]

# 译文长度比例区间
TRANSLATION_RATIO_MIN = 0.6
TRANSLATION_RATIO_MAX = 3.0

# 句末标点(英文 + 中文)
SENTENCE_END_CHARS = ".!?。!?…\"')]}"


@dataclass
class IntegrityReport:
    ok: bool = True
    summary: str = ""
    issues: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    details: List[str] = field(default_factory=list)

    def add_issue(self, msg: str):
        self.issues.append(msg)
        self.ok = False

    def add_warning(self, msg: str):
        """软警告: 提示人工留意,但不判定整体失败。"""
        self.warnings.append(msg)

    def add_detail(self, msg: str):
        self.details.append(msg)

    def to_text(self) -> str:
        lines: List[str] = []
        lines.append("✅ 通过" if self.ok else "❌ 未通过")
        lines.append(f"\n【概要】\n{self.summary}")
        if self.issues:
            lines.append("\n【发现的问题】")
            for it in self.issues:
                lines.append(f"  • {it}")
        if self.warnings:
            lines.append("\n【提示(仅供人工留意,不影响通过)】")
            for w in self.warnings:
                lines.append(f"  • {w}")
        if self.details:
            lines.append("\n【详细信息】")
            for d in self.details:
                lines.append(f"  • {d}")
        return "\n".join(lines)


# ============================================================
# 文档完整性
# ============================================================
def check_document_integrity(
    original_subtitle_path: str,
    chapter_files: List[ChapterFile],
    expect_translation: bool = True,
) -> IntegrityReport:
    """
    expect_translation:
        英文字幕传 True(检查每章必须有非空译文)
        中文字幕传 False(不检查译文)
    """
    rep = IntegrityReport()

    original_blocks = parse_subtitle_file(original_subtitle_path)
    original_ts_list = [b.timestamp for b in original_blocks]
    original_ts_count = len(original_ts_list)

    original_ts_multiset: dict = {}
    for ts in original_ts_list:
        original_ts_multiset[ts] = original_ts_multiset.get(ts, 0) + 1

    # ---- 1) 只收集每章核心段的时间戳(重叠段不算) ----
    chapter_core_ts: List[List[str]] = []
    total_core = 0
    for cf in chapter_files:
        ts_in_file = read_core_timestamps(cf.file_path)
        chapter_core_ts.append(ts_in_file)
        total_core += len(ts_in_file)

    # 核心段 multiset
    core_ts_multiset: dict = {}
    for ts_list in chapter_core_ts:
        for ts in ts_list:
            core_ts_multiset[ts] = core_ts_multiset.get(ts, 0) + 1

    # 章内时间顺序
    for cf, ts_list in zip(chapter_files, chapter_core_ts):
        for i in range(1, len(ts_list)):
            if _ts_to_seconds(ts_list[i]) < _ts_to_seconds(ts_list[i - 1]):
                rep.add_issue(
                    f"第 {cf.chapter} 章核心段内部时间戳乱序: {ts_list[i-1]} -> {ts_list[i]}"
                )

    # 跨章顺序(核心段)
    for i in range(1, len(chapter_core_ts)):
        prev = chapter_core_ts[i - 1]
        cur = chapter_core_ts[i]
        if prev and cur:
            if _ts_to_seconds(prev[-1]) >= _ts_to_seconds(cur[0]):
                rep.add_issue(
                    f"第 {chapter_files[i-1].chapter} 章核心段末时间戳({prev[-1]}) "
                    f">= 第 {chapter_files[i].chapter} 章核心段首时间戳({cur[0]})"
                )

    # 核心段遗漏 / 多出(应与原始严格一致)
    for ts, cnt in original_ts_multiset.items():
        got = core_ts_multiset.get(ts, 0)
        if got < cnt:
            rep.add_issue(f"时间戳 {ts} 核心段出现 {got} 次,原始 {cnt} 次(可能遗漏)")
    for ts, cnt in core_ts_multiset.items():
        orig = original_ts_multiset.get(ts, 0)
        if cnt > orig:
            rep.add_issue(f"时间戳 {ts} 核心段出现 {cnt} 次,原始仅 {orig} 次(可能重复)")

    # 核心段总数比对
    if total_core != original_ts_count:
        rep.add_issue(
            f"核心段数不一致: 原始 {original_ts_count} 段, 各章核心段合计 {total_core} 段"
        )

    # ---- 2) 句尾标点软警告 ----
    # 只在"强信号"时提示: 上一章核心段最后一段没有以任何句末标点收尾
    # (说明那句话很可能还没说完就被切到了下一章)。
    # 不再用"下一章以连词/小写开头"判据 —— 英文里 But/And 开头是正常新句,容易误报。
    for i in range(1, len(chapter_files)):
        prev_cf = chapter_files[i - 1]
        cur_cf = chapter_files[i]
        _, prev_last = read_core_first_last_text(prev_cf.file_path)

        if prev_last:
            tail = prev_last.rstrip()
            # 以逗号/连字符/连词结尾,或干脆没有任何句末标点 → 强烈怀疑句子没说完
            ends_open = bool(tail) and (
                tail[-1] in ",;:-—" or tail[-1] not in SENTENCE_END_CHARS
            )
            last_word = tail.split()[-1].lower().strip(",.;:-—") if tail.split() else ""
            ends_conj = last_word in ("and", "but", "so", "or", "because", "the", "a", "to", "of")
            if ends_open or ends_conj:
                rep.add_warning(
                    f"第 {prev_cf.chapter}/{cur_cf.chapter} 章边界可能切在句子中间: "
                    f"上一章结尾未以句末标点收束(\"…{tail[-30:]}\")"
                )

    # ---- 3) 译文检查 ----
    if expect_translation:
        for cf in chapter_files:
            translation = read_chapter_translation(cf.file_path)
            if not translation:
                rep.add_issue(f"第 {cf.chapter} 章《{cf.title}》缺少【中文译文】")
                continue
            for marker in TRANSLATION_FAILURE_MARKERS:
                if marker in translation:
                    rep.add_issue(
                        f"第 {cf.chapter} 章《{cf.title}》译文含失败标记: \"{marker}\""
                    )
                    break
            ch_chars = sum(1 for c in translation if "\u4e00" <= c <= "\u9fff")
            en_words = read_chapter_english_word_count(cf.file_path)
            if en_words >= 30:
                ratio = ch_chars / en_words if en_words else 0
                if ratio < TRANSLATION_RATIO_MIN:
                    rep.add_issue(
                        f"第 {cf.chapter} 章《{cf.title}》译文偏短: "
                        f"中文 {ch_chars} 字 / 英文 {en_words} 词 = {ratio:.2f}"
                        f"(低于 {TRANSLATION_RATIO_MIN},可能漏翻或被截断)"
                    )
                elif ratio > TRANSLATION_RATIO_MAX:
                    rep.add_issue(
                        f"第 {cf.chapter} 章《{cf.title}》译文偏长: "
                        f"中文 {ch_chars} 字 / 英文 {en_words} 词 = {ratio:.2f}"
                        f"(高于 {TRANSLATION_RATIO_MAX},模型可能跑题)"
                    )

    # ---- 4) 概要 + 详情 ----
    rep.summary = (
        f"原始字幕段数:   {original_ts_count}\n"
        f"各章核心段合计: {total_core}\n"
        f"切片文件数:     {len(chapter_files)}\n"
        f"译文检查:       {'已启用' if expect_translation else '已跳过(中文字幕)'}\n"
        f"(文档每章前后各重叠 1 段,重叠段不计入核心核对)"
    )
    for cf in chapter_files:
        translation_info = ""
        if expect_translation:
            translation_info = (
                f",译文 {cf.translation_chars} 字" if cf.has_translation else ",⚠ 无译文"
            )
        ov = cf.overlap_prev_count + cf.overlap_next_count
        ov_info = f",重叠 {ov} 段" if ov else ""
        rep.add_detail(
            f"第 {cf.chapter} 章 [{cf.start_time}-{cf.end_time}] 《{cf.title}》: "
            f"核心 {cf.core_block_count} 段{ov_info}{translation_info}"
        )

    return rep


# ============================================================
# 视频完整性(适配重叠)
# ============================================================
def check_video_integrity(
    original_video_path: str,
    segments: List[VideoSegment],
    tolerance_seconds: float = 2.0,
    overlap_seconds: float = 2.0,
) -> IntegrityReport:
    rep = IntegrityReport()

    total = get_video_duration(original_video_path)
    if total <= 0:
        rep.add_issue("无法读取原视频时长(ffprobe 失败)")
        return rep

    sorted_segs = sorted(segments, key=lambda s: s.start_seconds)
    n = len(sorted_segs)
    sum_dur = sum(s.duration for s in segments)

    # 预期: 每个内部边界两侧各延伸 overlap,所以总时长比原视频多 (n-1)*2*overlap
    expected_extra = max(0, n - 1) * 2 * overlap_seconds
    expected_sum = total + expected_extra

    rep.summary = (
        f"原视频时长:     {_fmt(total)}  ({total:.2f}s)\n"
        f"切片合计时长:   {_fmt(sum_dur)} ({sum_dur:.2f}s)\n"
        f"预期合计时长:   {_fmt(expected_sum)} ({expected_sum:.2f}s) "
        f"= 原视频 + {n-1} 处边界 × 2 × {overlap_seconds:.0f}s 重叠\n"
        f"切片文件数:     {n}"
    )

    # 总时长核对:
    # 无损切割(-c copy)会把每段对齐到关键帧,只会让切片"变长"不会变短,
    # 所以"切片合计 >= 预期"是正常的(每段最多多出一个关键帧间隔,通常几秒)。
    # 真正的危险是"切片合计明显短于预期" —— 那才意味着可能丢了内容。
    # 因此这里用非对称判据: 偏短超过容差 → 报错;偏长 → 只要不离谱就接受。
    shortfall = expected_sum - sum_dur          # 正数 = 实测比预期短(危险)
    overshoot = sum_dur - expected_sum          # 正数 = 实测比预期长(关键帧正常现象)
    if shortfall > tolerance_seconds:
        rep.add_issue(
            f"切片合计时长比预期(含重叠)短 {shortfall:.2f}s,"
            f"超过容差 {tolerance_seconds:.2f}s(可能有内容丢失)"
        )
    else:
        # 偏长容许范围: 每段允许多出大约一个关键帧间隔(这里宽松取 每段 ~10s)
        overshoot_tol = max(15.0, n * 10.0)
        if overshoot > overshoot_tol:
            rep.add_warning(
                f"切片合计比预期长 {overshoot:.1f}s(无损切割对齐关键帧所致),"
                f"通常无碍;若担心可改用精确切割。"
            )

    # 相邻切片: 预期是重叠(cur.start < prev.end),重叠量应约等于 2*overlap
    for i in range(1, n):
        prev = sorted_segs[i - 1]
        cur = sorted_segs[i]
        overlap_amt = prev.end_seconds - cur.start_seconds   # 正数 = 重叠
        if overlap_amt < -tolerance_seconds:
            # 不仅没重叠,还有间隙 → 可能丢内容
            rep.add_issue(
                f"第 {prev.chapter} 章结尾 {_fmt(prev.end_seconds)} 与 "
                f"第 {cur.chapter} 章开头 {_fmt(cur.start_seconds)} 之间有 "
                f"{-overlap_amt:.2f}s 间隙(可能丢失内容)"
            )
        else:
            expected_ov = 2 * overlap_seconds
            if abs(overlap_amt - expected_ov) > tolerance_seconds + 1.0:
                rep.add_warning(
                    f"第 {prev.chapter}/{cur.chapter} 章边界重叠 {overlap_amt:.1f}s,"
                    f"与预期 {expected_ov:.0f}s 略有出入(关键帧对齐所致,通常无碍)"
                )

    if sorted_segs and sorted_segs[0].start_seconds > tolerance_seconds:
        rep.add_issue(
            f"第一段从 {_fmt(sorted_segs[0].start_seconds)} 开始,可能丢失了开头"
        )

    for s in sorted_segs:
        rep.add_detail(
            f"第 {s.chapter} 章 《{s.title}》: "
            f"{_fmt(s.start_seconds)} - {_fmt(s.end_seconds)},时长 {_fmt(s.duration)}"
        )

    return rep


def _fmt(sec: float) -> str:
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"
