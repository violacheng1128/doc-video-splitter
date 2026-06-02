"""
视频切分器
==========
按 ChapterPlan 用 ffmpeg 无损切视频。

无损切割原理: `-c copy` 不重新编码,直接复制流。代价是切割点会对齐到最近的关键帧,
可能比目标时间早 0~2 秒。对讲解类视频完全够用,而且速度极快(几秒钟切完)。

文件命名: 原文件名_chapterN_章节标题.mp4
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List

from ai_client import ChapterPlan
from subtitle_parser import SubtitleBlock
from chapter_splitter import compute_video_cut_ranges


@dataclass
class VideoSegment:
    chapter: int
    title: str
    file_path: str
    start_seconds: float
    end_seconds: float
    duration: float


def _safe_filename_part(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s)
    return s.strip().strip(".")[:60]


def _seconds_to_ffmpeg_ts(sec: float) -> str:
    """ffmpeg 接受 HH:MM:SS.mmm 或纯秒数,这里输出 HH:MM:SS.mmm 更直观。"""
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec - h * 3600 - m * 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def check_ffmpeg() -> bool:
    """检查系统是否有 ffmpeg。macOS 上通常 brew install ffmpeg。"""
    return shutil.which("ffmpeg") is not None


def get_video_duration(video_path: str) -> float:
    """用 ffprobe 拿视频总时长(秒)。"""
    if shutil.which("ffprobe") is None:
        return 0.0
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def split_video_by_chapters(
    video_path: str,
    plans: List[ChapterPlan],
    output_dir: str,
    blocks: List[SubtitleBlock] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
    extend_last_to_video_end: bool = True,
    overlap_seconds: float = 2.0,
    overlap_blocks: int = 1,
) -> List[VideoSegment]:
    """
    主入口。
    - video_path: 原视频
    - plans:      章节方案
    - output_dir: 输出目录
    - blocks:     字幕段列表。提供时启用"智能重叠"——视频边界会与文档一致地
                  向外扩展到完整句子,确保不会把一句话切到两个视频里。
                  若为 None,退化为旧的"固定 ±overlap_seconds 秒"重叠。
    - extend_last_to_video_end:
        最后一章结束时间延长到视频实际末尾(片尾、致谢等通常没字幕)。
    - overlap_seconds:
        关键帧物理偏差的兜底余量,在智能重叠边界基础上再各加这么多秒(默认 2)。
    - overlap_blocks:
        智能重叠至少向外扩展的段数(默认 1),与文档保持一致。
    """
    if not check_ffmpeg():
        raise RuntimeError(
            "未找到 ffmpeg。请先安装:\n"
            "    macOS:  brew install ffmpeg\n"
            "    或从 https://ffmpeg.org 下载。"
        )

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    # 清空旧产物
    for old in out.glob("*.mp4"):
        try:
            old.unlink()
        except Exception:
            pass

    src = Path(video_path)
    base_name = src.stem  # 不含扩展名

    video_total = get_video_duration(video_path)
    n = len(plans)

    # ---- 计算每章切割区间 ----
    if blocks:
        # 智能重叠: 与文档共用同一套"扩展到完整句子"的边界
        cut_ranges = compute_video_cut_ranges(
            blocks=blocks,
            plans=plans,
            video_total=video_total,
            overlap_blocks=overlap_blocks,
            extra_seconds=overlap_seconds,
            extend_last_to_video_end=extend_last_to_video_end,
        )
    else:
        # 退化: 固定 ±overlap_seconds 秒
        cut_ranges = []
        for i, plan in enumerate(plans):
            cs = plan.start_seconds
            ce = (plans[i + 1].start_seconds if i + 1 < n
                  else (video_total if (extend_last_to_video_end and video_total > 0) else plan.end_seconds))
            if ce <= cs:
                ce = max(plan.end_seconds, cs + 1)
            st = max(0.0, cs - overlap_seconds) if i > 0 else cs
            if i + 1 < n:
                en = ce + overlap_seconds
                if video_total > 0:
                    en = min(en, video_total)
            else:
                en = ce
            if en <= st:
                en = st + 1
            cut_ranges.append((st, en))

    segments: List[VideoSegment] = []
    for i, plan in enumerate(plans):
        start, end = cut_ranges[i]

        title_part = _safe_filename_part(plan.title)
        out_name = f"{base_name}_chapter{plan.chapter}_{title_part}.mp4"
        out_path = out / out_name

        # 用 -ss 在 -i 之前 = 快速 seek;-c copy = 流复制不重编码
        cmd = [
            "ffmpeg",
            "-y",
            "-ss", _seconds_to_ffmpeg_ts(start),
            "-to", _seconds_to_ffmpeg_ts(end),
            "-i", str(src),
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-map_metadata", "0",
            str(out_path),
        ]

        if progress_cb:
            progress_cb(i + 1, n, f"切割第 {plan.chapter} 章: {plan.title}")

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg 切割第 {plan.chapter} 章失败:\n{result.stderr[-1000:]}"
            )

        actual_dur = get_video_duration(str(out_path))
        segments.append(
            VideoSegment(
                chapter=plan.chapter,
                title=plan.title,
                file_path=str(out_path),
                start_seconds=start,
                end_seconds=end,
                duration=actual_dur if actual_dur > 0 else (end - start),
            )
        )

    return segments
