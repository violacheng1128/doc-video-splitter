"""
章节切分器
==========
把字幕按 AI 返回的 ChapterPlan 切成多个 chapterX.txt。

输出格式:
    # 第 1 章: 标题
    # 时间范围: 00:00 - 03:26
    # 字幕段数: 4 (核心 3 + 重叠 1)

    # ↑ 以上 1 段与上一章重叠
    00:00
    上一章最后一段...

    ────────────────────────
    00:19
    本章核心内容...

    03:00
    本章核心内容...
    ────────────────────────

    # ↓ 以下 1 段与下一章重叠
    03:26
    下一章第一段...

    ────────────────────────
    【中文译文】

    (覆盖核心段 + 重叠段的整段流畅译文)

重叠规则(改动 4):
- 每章在文档里,开头多保留上一章的最后 1 段,结尾多保留下一章的第 1 段。
- 第一章没有"上一章",所以开头不重叠;最后一章没有"下一章",所以结尾不重叠。
- 重叠段用注释行标记,便于人眼识别。
- 翻译(选项 B)覆盖"核心段 + 前后重叠段",保证文档自洽。

中文字幕则只输出原文段(中文段+时间戳),不附译文。

文件命名: chapter1.txt, chapter2.txt, ...
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from ai_client import ChapterPlan
from subtitle_parser import SubtitleBlock


# 整段译文与原文之间的分隔符
TRANSLATION_DIVIDER = "─" * 40
TRANSLATION_HEADER = "【中文译文】"

# 核心段区域的起止标记(便于完整性检查精确区分核心段与重叠段)
CORE_BEGIN_MARKER = "# ===== 本章正文开始 ====="
CORE_END_MARKER = "# ===== 本章正文结束 ====="

# 文档重叠: 至少前后各保留几段(智能重叠会在此基础上向外扩展到句子边界)
DOC_OVERLAP_BLOCKS = 1

# 句末标点(英文 + 中文)。某段文本以这些字符结尾,视为"一句话说完了"。
SENTENCE_END_CHARS = ".!?。!?…"

# 智能扩展时,向一个方向最多扩展多少段(安全上限,避免极端情况无限扩展)
MAX_SMART_OVERLAP_BLOCKS = 12


def _ends_sentence(text: str) -> bool:
    """判断一段文本是不是以一句完整话的结尾收束(忽略尾部引号/括号/空白)。"""
    if not text:
        return True  # 空段视为不阻断
    s = text.rstrip().rstrip('"\'””’)）]】》')
    if not s:
        return True
    return s[-1] in SENTENCE_END_CHARS


def _starts_lower_continuation(text: str) -> bool:
    """
    判断一段文本是不是'上一句的延续'(以小写字母或连词开头)。
    这是比标点更可靠的信号: 转写把一句话断行时,后半段通常以小写字母开头
    (例: 'Words flow.' 之后的 'like a stream...')。即使前一段被加了假句号,
    只要后一段是小写开头,就说明它俩其实是同一句话。
    """
    if not text:
        return False
    s = text.lstrip().lstrip('"\'“‘([【《')
    if not s:
        return False
    first = s.split()[0] if s.split() else ""
    if not first:
        return False
    # 小写字母开头 → 延续
    if first[0].islower():
        return True
    # 常见连词开头(即使首字母被转写工具误大写)也视为延续
    lw = first.lower().strip(",.;:")
    return lw in ("and", "but", "so", "or", "nor", "yet",
                  "because", "which", "that", "like", "then", "as")


def _is_real_boundary(blocks: List[SubtitleBlock], idx: int) -> bool:
    """
    判断 blocks[idx-1] 和 blocks[idx] 之间是不是一个'真正的句子边界'。
    条件: 前一段以句末标点收束(可能是假的),且后一段不是小写/连词延续。
    两个条件都满足,才认为这里一句话真的说完了、下一句真的开始了。
    """
    if idx <= 0 or idx >= len(blocks):
        return True
    prev_text = blocks[idx - 1].text
    cur_text = blocks[idx].text
    if not _ends_sentence(prev_text):
        return False
    if _starts_lower_continuation(cur_text):
        return False
    return True


def smart_overlap_after(blocks: List[SubtitleBlock], boundary_idx: int,
                        min_blocks: int = DOC_OVERLAP_BLOCKS) -> List[SubtitleBlock]:
    """
    计算"上一章结尾向后多带的段"(即下一章开头的若干段)。
    boundary_idx: 下一章第一段在 blocks 中的下标(切点处)。
    规则: 从 boundary_idx 开始,至少带 min_blocks 段;然后只要"带上的最后一段"
          与"它的下一段"之间还不是真正的句子边界(即下一段是延续),就继续向后多带,
          直到遇到真正的句子边界(或安全上限/字幕结尾)。
    """
    n = len(blocks)
    if boundary_idx >= n:
        return []
    end = min(boundary_idx + max(1, min_blocks), n)   # 先满足最少段数
    # 只要 end 处不是真正的句子边界(end-1 这段还没说完、end 这段是延续),继续带
    while end < n and end < boundary_idx + MAX_SMART_OVERLAP_BLOCKS:
        if _is_real_boundary(blocks, end):
            break
        end += 1
    return blocks[boundary_idx:end]


def smart_overlap_before(blocks: List[SubtitleBlock], boundary_idx: int,
                         min_blocks: int = DOC_OVERLAP_BLOCKS) -> List[SubtitleBlock]:
    """
    计算"下一章开头向前多带的段"(即上一章结尾的若干段)。
    boundary_idx: 下一章第一段在 blocks 中的下标(切点处)。
    规则: 从 boundary_idx-min_blocks 起,至少带 min_blocks 段;然后只要 start 处
          不是真正的句子边界(即 start 这段是上一句的延续),就继续向前多带,
          直到 start 落在一个真正的句子边界上(本段是一句话的真正开头)。
    """
    if boundary_idx <= 0:
        return []
    start = max(0, boundary_idx - max(1, min_blocks))   # 先满足最少段数
    while start > 0 and (boundary_idx - start) < MAX_SMART_OVERLAP_BLOCKS:
        if _is_real_boundary(blocks, start):
            break
        start -= 1
    return blocks[start:boundary_idx]

# 重叠区标记
OVERLAP_PREV_MARKER = "# ↑ 以上 {n} 段与上一章重叠"
OVERLAP_NEXT_MARKER = "# ↓ 以下 {n} 段与下一章重叠"


@dataclass
class ChapterFile:
    chapter: int
    title: str
    file_path: str
    block_count: int          # 文档里实际写入的总段数(核心 + 重叠)
    core_block_count: int     # 仅核心段数(用于完整性核对,核心段合计应 == 原始段数)
    overlap_prev_count: int   # 开头与上一章重叠的段数
    overlap_next_count: int   # 结尾与下一章重叠的段数
    start_time: str           # 核心段的起始时间(AI 切点)
    end_time: str             # 核心段的结束时间(AI 切点)
    has_translation: bool = False
    translation_chars: int = 0


def _safe_filename_part(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s)
    return s.strip().strip(".")[:80]


def assign_blocks_to_chapters(
    blocks: List[SubtitleBlock], plans: List[ChapterPlan]
) -> List[List[SubtitleBlock]]:
    """
    根据每章的 start_seconds,把每个 block 归给某一章(核心归属,不含重叠)。
    规则: block 属于章 i,当且仅当 plan[i].start_seconds <= block.seconds < plan[i+1].start_seconds
    最后一章把剩余的全部收纳。
    """
    n = len(plans)
    result: List[List[SubtitleBlock]] = [[] for _ in range(n)]
    starts = [p.start_seconds for p in plans]

    for b in blocks:
        chosen = 0
        for i in range(n):
            if b.seconds >= starts[i]:
                chosen = i
            else:
                break
        result[chosen].append(b)

    return result


# 兼容旧的下划线命名
_assign_blocks_to_chapters = assign_blocks_to_chapters


@dataclass
class ChapterLayout:
    """一章在文档里的完整布局: 重叠段 + 核心段。"""
    plan: ChapterPlan
    prev_overlap: List[SubtitleBlock]   # 开头处来自上一章的段
    core: List[SubtitleBlock]           # 本章核心段
    next_overlap: List[SubtitleBlock]   # 结尾处来自下一章的段

    @property
    def all_blocks(self) -> List[SubtitleBlock]:
        return self.prev_overlap + self.core + self.next_overlap


def build_chapter_layouts(
    blocks: List[SubtitleBlock],
    plans: List[ChapterPlan],
    overlap: int = DOC_OVERLAP_BLOCKS,
) -> List[ChapterLayout]:
    """
    把每章的核心段算出来,并用"智能重叠"在前后挂上相邻章节的段:
    - 至少前后各挂 overlap 段;
    - 若挂上的段还没把一句话说完,则继续向外扩展,直到那句话完整为止。
    这样即使 AI 把切点切在了一句话中间,重叠后两侧文件里那句话也都是完整的。
    第一章开头不挂、最后一章结尾不挂。
    """
    core_groups = assign_blocks_to_chapters(blocks, plans)
    n = len(plans)

    # 算出每章核心段在全局 blocks 中的起止下标 [start_idx, end_idx)
    bounds: List[tuple] = []
    cursor = 0
    for i in range(n):
        cnt = len(core_groups[i])
        bounds.append((cursor, cursor + cnt))
        cursor += cnt

    layouts: List[ChapterLayout] = []
    for i in range(n):
        core = core_groups[i]
        start_idx, end_idx = bounds[i]

        # 开头重叠: 向前智能扩展到一句话的开头(boundary 是本章核心第一段的下标)
        prev_overlap: List[SubtitleBlock] = []
        if i > 0:
            prev_overlap = smart_overlap_before(blocks, start_idx, min_blocks=overlap)

        # 结尾重叠: 向后智能扩展到一句话的结尾(boundary 是下一章核心第一段的下标 = end_idx)
        next_overlap: List[SubtitleBlock] = []
        if i < n - 1:
            next_overlap = smart_overlap_after(blocks, end_idx, min_blocks=overlap)

        layouts.append(
            ChapterLayout(
                plan=plans[i],
                prev_overlap=prev_overlap,
                core=core,
                next_overlap=next_overlap,
            )
        )

    return layouts


def split_chapters_to_files(
    blocks: List[SubtitleBlock],
    plans: List[ChapterPlan],
    output_dir: str,
    translations: Dict[int, str] | None = None,   # {chapter_number: 整章中文译文}
    overlap: int = DOC_OVERLAP_BLOCKS,
) -> List[ChapterFile]:
    """
    主入口。
    - blocks:        字幕全文(已解析)
    - plans:         AI 返回的章节方案
    - output_dir:    输出目录(默认 split_output_cc)
    - translations:  {chapter: 整章中文译文}, 英文字幕时传入;中文字幕传 None
    - overlap:       文档前后各重叠几段(默认 1)
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    # 清空旧的 chapterX.txt
    for old in out.glob("chapter*.txt"):
        try:
            old.unlink()
        except Exception:
            pass

    layouts = build_chapter_layouts(blocks, plans, overlap=overlap)

    files: List[ChapterFile] = []
    for layout in layouts:
        plan = layout.plan
        fname = f"chapter{plan.chapter}.txt"
        fpath = out / fname

        chapter_translation = ""
        if translations is not None:
            chapter_translation = (translations.get(plan.chapter, "") or "").strip()

        _write_chapter_file(fpath, layout, chapter_translation)

        ch_chars = sum(1 for c in chapter_translation if "\u4e00" <= c <= "\u9fff")

        files.append(
            ChapterFile(
                chapter=plan.chapter,
                title=plan.title,
                file_path=str(fpath),
                block_count=len(layout.all_blocks),
                core_block_count=len(layout.core),
                overlap_prev_count=len(layout.prev_overlap),
                overlap_next_count=len(layout.next_overlap),
                start_time=plan.start_time,
                end_time=plan.end_time,
                has_translation=bool(chapter_translation),
                translation_chars=ch_chars,
            )
        )

    return files


def _write_chapter_file(
    fpath: Path,
    layout: ChapterLayout,
    chapter_translation: str,
) -> None:
    """把一章写到磁盘。包含重叠标记、原文段、整段译文。"""
    plan = layout.plan
    with open(fpath, "w", encoding="utf-8") as f:
        # ---- 头部元信息 ----
        f.write(f"# 第 {plan.chapter} 章: {plan.title}\n")
        f.write(f"# 时间范围: {plan.start_time} - {plan.end_time}\n")
        core_n = len(layout.core)
        ov = len(layout.prev_overlap) + len(layout.next_overlap)
        if ov:
            f.write(f"# 字幕段数: {core_n + ov} (核心 {core_n} + 重叠 {ov})\n")
        else:
            f.write(f"# 字幕段数: {core_n}\n")
        f.write("\n")

        # ---- 开头重叠段(来自上一章) ----
        if layout.prev_overlap:
            f.write(OVERLAP_PREV_MARKER.format(n=len(layout.prev_overlap)) + "\n\n")
            for b in layout.prev_overlap:
                f.write(f"{b.timestamp}\n{b.text}\n\n")

        # ---- 核心段(用标记包裹,便于完整性检查精确提取) ----
        f.write(CORE_BEGIN_MARKER + "\n\n")
        for b in layout.core:
            f.write(f"{b.timestamp}\n{b.text}\n\n")
        f.write(CORE_END_MARKER + "\n\n")

        # ---- 结尾重叠段(来自下一章) ----
        if layout.next_overlap:
            f.write(OVERLAP_NEXT_MARKER.format(n=len(layout.next_overlap)) + "\n\n")
            for b in layout.next_overlap:
                f.write(f"{b.timestamp}\n{b.text}\n\n")

        # ---- 整章中文译文(覆盖核心 + 重叠) ----
        if chapter_translation:
            f.write(TRANSLATION_DIVIDER + "\n")
            f.write(TRANSLATION_HEADER + "\n\n")
            f.write(chapter_translation.rstrip())
            f.write("\n")


def get_translation_source_blocks(
    blocks: List[SubtitleBlock],
    plans: List[ChapterPlan],
    overlap: int = DOC_OVERLAP_BLOCKS,
) -> Dict[int, List[SubtitleBlock]]:
    """
    为翻译准备每章的源文本段(选项 B: 核心段 + 前后智能重叠段)。
    返回 {chapter_number: [block, ...]},顺序即文档里的顺序。
    """
    layouts = build_chapter_layouts(blocks, plans, overlap=overlap)
    return {lay.plan.chapter: lay.all_blocks for lay in layouts}


def compute_video_cut_ranges(
    blocks: List[SubtitleBlock],
    plans: List[ChapterPlan],
    video_total: float,
    overlap_blocks: int = DOC_OVERLAP_BLOCKS,
    extra_seconds: float = 2.0,
    extend_last_to_video_end: bool = True,
) -> List[tuple]:
    """
    计算每章视频切割的 [start_sec, end_sec],与文档用同一套"智能重叠"边界。
    思路:
      - 每章核心时间区间是 [本章切点, 下一章切点]。
      - 用智能重叠把边界向外扩展到"完整句子": 章首向前扩展到 prev_overlap 第一段的时间,
        章尾向后扩展到 next_overlap 最后一段的"结束时间"(= 该段的下一段时间戳,
        近似为该段时间戳 + 其覆盖时长;末尾用 video_total 兜底)。
      - 再在这个基础上各加 extra_seconds 秒,用来兜底无损切割的关键帧物理偏差。
      - 第一章开头不向前越过 0,最后一章结尾延到视频末尾。
    返回 [(start, end), ...],与 plans 一一对应。
    """
    layouts = build_chapter_layouts(blocks, plans, overlap=overlap_blocks)
    n = len(layouts)

    # 为了把"某段结束时间"算准,预建 id->下标 映射
    idx_of = {id(b): i for i, b in enumerate(blocks)}
    def block_end_time(b: SubtitleBlock) -> float:
        """一段字幕的结束时间 ≈ 下一段的开始时间;最后一段用视频总长兜底。"""
        idx = idx_of.get(id(b), None)
        if idx is None:
            return b.seconds
        if idx + 1 < len(blocks):
            return blocks[idx + 1].seconds
        return video_total if video_total > 0 else b.seconds

    ranges: List[tuple] = []
    for i, lay in enumerate(layouts):
        # 智能重叠后,本章在文档里实际覆盖的第一段和最后一段
        first_block = lay.all_blocks[0]
        last_block = lay.all_blocks[-1]

        start = first_block.seconds
        end = block_end_time(last_block)

        # 加关键帧兜底余量
        if i > 0:
            start = max(0.0, start - extra_seconds)
        else:
            start = 0.0  # 第一章从头开始
        if i < n - 1:
            end = end + extra_seconds
            if video_total > 0:
                end = min(end, video_total)
        else:
            # 最后一章延到视频末尾
            end = video_total if (extend_last_to_video_end and video_total > 0) else end

        if end <= start:
            end = start + 1
        ranges.append((start, end))

    return ranges


# ---------- 读取辅助(供完整性检查用) ----------
def _read_core_region(file_path: str) -> List[str]:
    """读出核心段区域(CORE_BEGIN ~ CORE_END 之间)的所有行。"""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return []
    bi = content.find(CORE_BEGIN_MARKER)
    ei = content.find(CORE_END_MARKER)
    if bi < 0 or ei < 0 or ei < bi:
        return []
    region = content[bi + len(CORE_BEGIN_MARKER): ei]
    return region.splitlines()


def read_core_timestamps(file_path: str) -> List[str]:
    """只读核心段(不含重叠段)的时间戳列表。完整性检查据此核对原始段数。"""
    ts_re = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
    out: List[str] = []
    for line in _read_core_region(file_path):
        m = ts_re.match(line)
        if m:
            out.append(m.group(1))
    return out


def read_core_first_last_text(file_path: str) -> tuple[str, str]:
    """
    返回核心段的(第一段正文, 最后一段正文)。
    用于句尾标点软警告: 看本章第一段是否大写开头、上一章最后一段是否句号结尾。
    """
    ts_re = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\s*$")
    texts: List[str] = []
    cur: List[str] = []
    seen_ts = False
    for line in _read_core_region(file_path):
        if ts_re.match(line):
            if cur:
                texts.append(" ".join(cur).strip())
                cur = []
            seen_ts = True
        elif seen_ts and line.strip():
            cur.append(line.strip())
    if cur:
        texts.append(" ".join(cur).strip())
    if not texts:
        return "", ""
    return texts[0], texts[-1]


def read_chapter_translation(file_path: str) -> str:
    """从一个 chapterX.txt 里把【中文译文】段落抽出来,返回纯文本。"""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return ""
    idx = content.find(TRANSLATION_HEADER)
    if idx < 0:
        return ""
    return content[idx + len(TRANSLATION_HEADER):].strip()


def read_chapter_english_word_count(file_path: str) -> int:
    """读取 chapterX.txt 里原文部分的单词总数(含重叠段),用于长度比例检查。"""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return 0

    # 切掉译文部分
    head_idx = content.find(TRANSLATION_HEADER)
    if head_idx > 0:
        # 译文 header 前面那条分隔线也一起切掉
        div_before = content.rfind(TRANSLATION_DIVIDER, 0, head_idx)
        cut = div_before if div_before > 0 else head_idx
        content = content[:cut]

    lines = [l for l in content.splitlines() if not l.startswith("#")]
    # 去掉时间戳行和分隔线
    ts_re = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\s*$")
    text_lines = [
        l for l in lines
        if not ts_re.match(l) and not l.strip().startswith("─")
    ]
    text = " ".join(text_lines)
    words = [w for w in text.split() if any(c.isalpha() for c in w)]
    return len(words)
