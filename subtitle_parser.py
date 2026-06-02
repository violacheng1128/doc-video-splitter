"""
字幕解析器
==========
输入: 用户给的字幕 TXT(也支持 RTF),格式形如:
    00:00
    Hi, everyone. So in this video...
    00:19
    In this video, I want to go into...
    03:26
    Words flow.

输出: 结构化的段落列表 [SubtitleBlock, ...],每个块包含:
    - index:       从 1 开始的全局序号(用于翻译时一一对应)
    - timestamp:   原始时间戳字符串 "00:00" / "1:23:45"
    - seconds:     时间戳换算成的秒数(用于视频切割)
    - text:        这段时间戳后面、下一个时间戳前面的所有正文(已合并多行)
"""
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List


# 时间戳正则: 支持 MM:SS 和 HH:MM:SS,行首独占一行
# 例如: "00:19" / "1:23:45" / "03:26"
TIMESTAMP_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


@dataclass
class SubtitleBlock:
    index: int          # 全局序号,从 1 开始
    timestamp: str      # 原始时间戳字符串
    seconds: float      # 转换为秒
    text: str           # 正文(可能跨多行,已合并为单行,中间用空格连接)

    def to_seconds(self) -> float:
        return self.seconds


def _ts_to_seconds(h: str, m: str, s: str | None) -> float:
    """把时间戳的三部分转成秒数。"""
    if s is None:
        # MM:SS 格式: 第一组是分,第二组是秒
        return int(h) * 60 + int(m)
    # HH:MM:SS 格式
    return int(h) * 3600 + int(m) * 60 + int(s)


def _read_text_file(path: str) -> str:
    """读 TXT 或 RTF。RTF 用 striprtf 提取纯文本,TXT 直接读。"""
    p = Path(path)
    suffix = p.suffix.lower()

    if suffix == ".rtf":
        try:
            from striprtf.striprtf import rtf_to_text
        except ImportError:
            raise RuntimeError("需要安装 striprtf: pip install striprtf")
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            return rtf_to_text(f.read())

    # TXT (或其他纯文本): 尝试常见编码
    for enc in ("utf-8", "utf-8-sig", "gbk", "gb18030", "latin-1"):
        try:
            with open(p, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    # 兜底
    with open(p, "rb") as f:
        return f.read().decode("utf-8", errors="ignore")


def parse_subtitle_file(path: str) -> List[SubtitleBlock]:
    """主入口: 把字幕文件解析成 SubtitleBlock 列表。"""
    raw = _read_text_file(path)
    lines = raw.splitlines()

    blocks: List[SubtitleBlock] = []
    cur_ts: str | None = None
    cur_sec: float = 0.0
    cur_text_parts: List[str] = []

    def flush():
        """把当前累积的文本作为一个 block 推入结果。"""
        if cur_ts is None:
            return
        text = " ".join(p.strip() for p in cur_text_parts if p.strip())
        # 即使 text 为空也保留时间戳(罕见,但保证完整性)
        blocks.append(
            SubtitleBlock(
                index=len(blocks) + 1,
                timestamp=cur_ts,
                seconds=cur_sec,
                text=text,
            )
        )

    for line in lines:
        m = TIMESTAMP_RE.match(line)
        if m:
            # 遇到新时间戳,先把上一段封存
            flush()
            g1, g2, g3 = m.group(1), m.group(2), m.group(3)
            cur_ts = line.strip()
            cur_sec = _ts_to_seconds(g1, g2, g3)
            cur_text_parts = []
        else:
            # 跳过完全空行
            if line.strip():
                cur_text_parts.append(line)

    # 收尾
    flush()

    if not blocks:
        raise ValueError(
            "未在文件中识别到任何时间戳。请确认字幕格式是否为\n"
            "    00:00\n    正文...\n    00:19\n    正文...\n这样的形式。"
        )
    return blocks


def detect_language(blocks: List[SubtitleBlock]) -> str:
    """
    简单启发式: 统计前若干段正文中的中文字符比例,
    > 30% 视为中文,否则视为英文。
    返回 "中文" 或 "英文"。
    """
    sample = " ".join(b.text for b in blocks[:30])
    if not sample:
        return "英文"
    total = len(sample)
    chinese = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    return "中文" if chinese / total > 0.3 else "英文"


def total_duration(blocks: List[SubtitleBlock]) -> float:
    """字幕覆盖的总时长(秒);取最后一段的时间戳。
    注意这只是字幕标记的最大时间点,不一定等于视频总时长。"""
    return blocks[-1].seconds if blocks else 0.0
