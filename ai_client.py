"""
AI 客户端 (OpenAI 兼容)
========================
- 用户在配置里填 api_key / base_url / model_name
- 走标准 /chat/completions 端点(OpenAI、DeepSeek、Moonshot、SiliconFlow、
  Together、Groq 以及绝大多数自建网关都兼容此格式)
- 仅依赖 `requests`,不强制安装 openai SDK,降低环境复杂度

本文件提供以下高层函数:
- split_into_chapters(blocks, ...)              -> List[ChapterPlan]
- translate_chapter_as_whole(blocks, plan, ...) -> str   # 整章中文译文
- check_chapter_length(blocks, ...)             -> (ok, hint)  # 翻译前长度检查
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import List, Tuple

import requests

from prompts import CHAPTER_SPLIT_PROMPT, TRANSLATION_PROMPT, CLEAN_TEXT_SECTION_TEMPLATE
from subtitle_parser import SubtitleBlock


# ---------- 数据结构 ----------
@dataclass
class ChapterPlan:
    chapter: int
    title: str
    start_time: str
    end_time: str
    start_seconds: float = 0.0
    end_seconds: float = 0.0


# ---------- 长度检查的阈值 ----------
# 单章字数超过这个值时,提示用户细分章节
# 大多数 OpenAI 兼容模型 max_tokens 默认 8192,
# 中文翻译大约 1.3-1.8 倍英文单词数,留余量,英文单词数上限 ≈ 4500
MAX_ENGLISH_WORDS_PER_CHAPTER = 4500
MAX_CHINESE_CHARS_PER_CHAPTER = 6000   # 中文字幕的极限


# ---------- 底层 HTTP 调用 ----------
# 超时策略说明:
#   connect_timeout: 建立 TCP+TLS 连接的最长时间。30 秒足够。
#   read_timeout:    流式模式下,这是"两次接收字节之间的最长间隔",
#                    不是整个请求的总时长。120 秒意味着只要 AI 还在持续
#                    往外吐字,我们就一直等,不会超时。
#   阿里云 dashscope、OpenAI、Claude 等都支持流式,首字节延迟通常 1-15 秒,
#   字节间隔通常远小于 1 秒,所以 120 秒非常宽松。
DEFAULT_CONNECT_TIMEOUT = 30
DEFAULT_READ_TIMEOUT = 120

# 默认重试次数(底层调用层面)
DEFAULT_MAX_RETRIES = 2  # 加上首次,共 3 次机会


def _chat_completion(
    api_key: str,
    base_url: str,
    model: str,
    messages: list,
    temperature: float = 0.2,
    max_tokens: int = 8192,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: int = DEFAULT_READ_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    on_chunk=None,      # 可选回调: on_chunk(accumulated_text, new_chunk_text)
                        # 用于让 UI 实时看到生成进度;None 则不回调
) -> str:
    """
    OpenAI 兼容的流式聊天调用。
    返回完整的 assistant 文本(把所有流式 chunk 拼起来)。

    出错策略:
      - 网络/超时类错误: 自动重试,指数退避
      - HTTP 4xx/5xx: 解析错误信息后抛 RuntimeError(不重试 4xx,重试 5xx)
      - 流式中断后已收到的部分文本: 如果有内容就当成功返回(避免长翻译白白浪费)
    """
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }

    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            return _do_stream_request(
                url, headers, payload,
                connect_timeout, read_timeout, on_chunk,
            )
        except _RetryableError as e:
            last_exc = e
            if attempt < max_retries:
                wait = 2 ** attempt + 1   # 1+1=2s, 2+1=3s, 4+1=5s
                if on_chunk:
                    on_chunk("", f"\n[网络问题,{wait} 秒后重试 ({attempt+1}/{max_retries})...]\n")
                time.sleep(wait)
                continue
            raise RuntimeError(_friendly_error(e)) from e
        except _NonRetryableError as e:
            # 4xx 之类的客户端错误,直接抛
            raise RuntimeError(str(e)) from e

    raise RuntimeError(_friendly_error(last_exc))


# ---------- 错误分类(决定要不要重试) ----------
class _RetryableError(Exception):
    """网络层、超时、5xx 服务端错误 — 可重试"""


class _NonRetryableError(Exception):
    """4xx 客户端错误(配置错、key 不对、模型不存在等)— 不要重试"""


def _friendly_error(e: Exception) -> str:
    """把底层异常翻译成对用户友好的中文提示。"""
    msg = str(e)
    if "Read timed out" in msg or "ReadTimeoutError" in msg or "read timeout" in msg:
        return (
            "AI API 读取超时:连接已建立但服务端长时间没有返回数据。\n"
            "可能原因:\n"
            "  1. 模型本身响应慢(尤其是单次请求内容较多时)\n"
            "  2. 网络抖动,中间链路丢包\n"
            "  3. 服务端临时过载\n"
            "建议:\n"
            "  • 在「API 设置 → 章节提示」里填\"请划分为 15-20 章\",让每次请求短一些\n"
            "  • 换更快的模型(如 qwen-turbo / qwen-plus / gpt-4o-mini)\n"
            "  • 稍等几分钟后重试"
        )
    if "ConnectTimeout" in msg or "Connection refused" in msg or "Failed to establish" in msg:
        return (
            "AI API 连接失败:无法建立到服务端的连接。\n"
            "请检查:\n"
            "  1. 网络是否正常(能否打开网页)\n"
            "  2. Base URL 是否填对(注意末尾的 /v1)\n"
            "  3. 是否需要科学上网"
        )
    return f"AI API 调用失败: {msg}"


def _do_stream_request(url, headers, payload, connect_timeout, read_timeout, on_chunk):
    """
    实际发起一次流式请求,逐块接收并拼接成完整文本。
    任何超时/网络问题抛 _RetryableError;HTTP 4xx 抛 _NonRetryableError。
    """
    try:
        resp = requests.post(
            url, headers=headers, json=payload,
            timeout=(connect_timeout, read_timeout),
            stream=True,
        )
    except requests.exceptions.Timeout as e:
        raise _RetryableError(f"Timeout: {e}") from e
    except requests.exceptions.ConnectionError as e:
        raise _RetryableError(f"ConnectionError: {e}") from e

    # 处理 HTTP 错误(注意流式响应的错误体也要先拿到)
    if resp.status_code != 200:
        body = ""
        try:
            body = resp.text[:600]
        except Exception:
            pass
        if 400 <= resp.status_code < 500 and resp.status_code != 408 and resp.status_code != 429:
            raise _NonRetryableError(
                f"HTTP {resp.status_code} (客户端错误,通常是 key/模型/参数有误)\n{body}"
            )
        # 408 超时、429 限流、5xx 都重试
        raise _RetryableError(f"HTTP {resp.status_code}\n{body}")

    accumulated = []
    try:
        for raw_line in resp.iter_lines(decode_unicode=False):
            if not raw_line:
                continue
            try:
                line = raw_line.decode("utf-8", errors="ignore").strip()
            except Exception:
                continue
            # SSE 格式: "data: {json}" 或 "data: [DONE]"
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            if not data_str:
                continue
            try:
                obj = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            # 标准 OpenAI 兼容格式: choices[0].delta.content
            try:
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    accumulated.append(piece)
                    if on_chunk:
                        try:
                            on_chunk("".join(accumulated), piece)
                        except Exception:
                            pass  # 回调出问题不影响主流程
            except (KeyError, IndexError, TypeError):
                continue
    except requests.exceptions.ChunkedEncodingError as e:
        # 流式过程中网络断开。如果已经收到内容,当部分成功返回;否则重试。
        if accumulated:
            return "".join(accumulated)
        raise _RetryableError(f"ChunkedEncodingError: {e}") from e
    except requests.exceptions.ReadTimeout as e:
        if accumulated:
            return "".join(accumulated)
        raise _RetryableError(f"ReadTimeout during stream: {e}") from e
    except requests.exceptions.ConnectionError as e:
        if accumulated:
            return "".join(accumulated)
        raise _RetryableError(f"ConnectionError during stream: {e}") from e
    finally:
        try:
            resp.close()
        except Exception:
            pass

    text = "".join(accumulated)
    if not text:
        # 流式结束但什么都没收到 — 可能是模型返回空
        raise _RetryableError("AI 返回了空内容(流式响应里没有任何文本块)")
    return text


# ---------- 工具函数 ----------
def _ts_to_seconds(ts: str) -> float:
    """把 'HH:MM:SS' 或 'MM:SS' 转秒。"""
    parts = ts.strip().split(":")
    parts = [int(p) for p in parts]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"无法解析时间戳: {ts}")


def _extract_json_array(text: str) -> str:
    """模型有时把 JSON 包在 markdown 代码块里,这里把它剥出来。"""
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
    if m:
        return m.group(1)
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def _count_words(text: str) -> int:
    """粗略英文单词计数。"""
    return len(text.split())


def _count_chinese_chars(text: str) -> int:
    """中文字符计数。"""
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


# ---------- 章节划分 ----------
def split_into_chapters(
    blocks: List[SubtitleBlock],
    api_key: str,
    base_url: str,
    model: str,
    language: str,           # "中文" 或 "英文"
    chapter_hint: str = "",  # 例如 "请划分为 8 到 12 章"
    clean_text: str = "",    # 可选: 不带时间戳的纯文本字幕(辅助 AI 判断语义边界)
    on_chunk=None,           # 流式回调: on_chunk(accumulated, new_piece)
) -> List[ChapterPlan]:
    """调 AI 划分章节,返回 ChapterPlan 列表(已按 chapter 排序)。"""

    subtitle_text = "\n".join(f"{b.timestamp}\n{b.text}" for b in blocks)

    # 如果用户提供了纯文本辅助文件,拼一段参考给 AI;否则留空
    clean_text_section = ""
    if clean_text and clean_text.strip():
        clean_text_section = CLEAN_TEXT_SECTION_TEMPLATE.format(
            clean_text=clean_text.strip()
        )

    prompt = CHAPTER_SPLIT_PROMPT.format(
        language=language,
        subtitle_text=subtitle_text,
        chapter_hint=chapter_hint or "请你自行判断合适的章节数量(一般 5-12 章)。",
        clean_text_section=clean_text_section,
    )

    content = _chat_completion(
        api_key=api_key,
        base_url=base_url,
        model=model,
        messages=[
            {"role": "system", "content": "你是一位严谨的视频内容编辑,擅长结构化分析。输出严格遵守 JSON 格式。"},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
        on_chunk=on_chunk,
    )

    json_str = _extract_json_array(content)
    try:
        raw = json.loads(json_str)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"AI 返回的不是合法 JSON,请检查模型输出。\n--- 原始内容 ---\n{content[:1000]}"
        ) from e

    plans: List[ChapterPlan] = []
    for item in raw:
        plan = ChapterPlan(
            chapter=int(item["chapter"]),
            title=str(item["title"]).strip(),
            start_time=str(item["start_time"]).strip(),
            end_time=str(item["end_time"]).strip(),
        )
        plan.start_seconds = _ts_to_seconds(plan.start_time)
        plan.end_seconds = _ts_to_seconds(plan.end_time)
        plans.append(plan)

    plans.sort(key=lambda x: x.chapter)
    if not plans:
        raise RuntimeError("AI 返回了空的章节列表。")
    return plans


# ---------- 章节长度预检 ----------
def check_chapter_length(
    chapter_blocks_groups: List[List[SubtitleBlock]],
    plans: List[ChapterPlan],
) -> Tuple[bool, str]:
    """
    翻译前预检每章长度。如果某章过长,返回 (False, 提示信息)。
    建议你修改 prompts.py 里的 chapter_hint,或在 GUI 里设置章节数量提示后重新分章。
    """
    issues: List[str] = []
    for plan, group in zip(plans, chapter_blocks_groups):
        text = " ".join(b.text for b in group)
        words = _count_words(text)
        ch_chars = _count_chinese_chars(text)

        # 中文字幕看中文字符数,英文字幕看英文单词数
        if ch_chars > MAX_CHINESE_CHARS_PER_CHAPTER:
            issues.append(
                f"  • 第 {plan.chapter} 章《{plan.title}》中文 {ch_chars} 字 "
                f"(超过单章上限 {MAX_CHINESE_CHARS_PER_CHAPTER} 字)"
            )
        elif words > MAX_ENGLISH_WORDS_PER_CHAPTER:
            issues.append(
                f"  • 第 {plan.chapter} 章《{plan.title}》英文 {words} 词 "
                f"(超过单章上限 {MAX_ENGLISH_WORDS_PER_CHAPTER} 词)"
            )

    if not issues:
        return True, ""

    msg = (
        "检测到以下章节过长,整章一次翻译可能因为模型输出 token 上限而被截断:\n"
        + "\n".join(issues)
        + "\n\n建议:\n"
        + "  1. 在「API 设置 → 章节提示」里填类似「请划分为 12-18 章」,引导 AI 切得更细;\n"
        + "  2. 或者换一个输出 token 上限更高的模型(如 gpt-4o、claude-3-5-sonnet);\n"
        + "  3. 然后重新点击「拆分文件」。"
    )
    return False, msg


# ---------- 翻译: 整章一次性 ----------
def translate_chapter_as_whole(
    blocks: List[SubtitleBlock],
    chapter_title: str,
    api_key: str,
    base_url: str,
    model: str,
    on_chunk=None,    # 流式回调: on_chunk(accumulated, new_piece)
) -> str:
    """
    把一整章的英文段落拼成完整文字稿,交给 AI 翻译成自然中文。
    返回值: 整段中文译文(已按内容自然分段,段间用空行)。

    底层 _chat_completion 已经包含了重试和友好错误信息。
    本函数捕获最终失败,转成 [翻译失败] 标记字符串,不抛异常,
    让流程能继续(后续完整性检查会发现失败标记)。
    """
    if not blocks:
        return ""

    english_text = " ".join(b.text.strip() for b in blocks if b.text.strip())

    prompt = TRANSLATION_PROMPT.format(
        chapter_title=chapter_title,
        english_text=english_text,
    )

    try:
        content = _chat_completion(
            api_key=api_key,
            base_url=base_url,
            model=model,
            messages=[
                {"role": "system", "content": "你是专业字幕译者,翻译准确、自然、地道。直接输出译文,不加任何解释。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=8192,
            on_chunk=on_chunk,
        )
        cleaned = _strip_translation_artifacts(content)
        if not cleaned.strip():
            return f"[翻译失败: 模型返回空内容]\n\n请重试或换其他模型。"
        return cleaned
    except Exception as e:
        return f"[翻译失败: {e}]\n\n本章翻译失败,请检查 API 配置或重试整个拆分流程。"


def _strip_translation_artifacts(text: str) -> str:
    """
    去掉 AI 偶尔会带上的:
    - 开头的 markdown 代码块标记
    - "以下是翻译:" 之类的客套话
    - 包裹整段的引号
    """
    s = text.strip()
    # 去掉 markdown 代码块
    if s.startswith("```"):
        # 去掉首行 ```... 和末尾 ```
        lines = s.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()

    # 去掉常见的开场白
    prefixes = [
        "以下是翻译:", "以下是中文译文:", "以下为翻译:", "翻译如下:",
        "中文译文:", "译文:",
        "以下是翻译:", "以下是中文译文:",
    ]
    for p in prefixes:
        if s.startswith(p):
            s = s[len(p):].lstrip()
            break

    # 去掉整段被双引号或单引号包裹的情况
    if len(s) > 4:
        if (s[0] in '"\u201c' and s[-1] in '"\u201d'):
            s = s[1:-1].strip()

    return s
