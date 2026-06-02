"""
文档分割工具 - 主界面
======================
简约风格,可调整大小。所有耗时操作走 QThread,不阻塞 UI。
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QFileDialog, QMessageBox, QPlainTextEdit,
    QStatusBar, QLineEdit, QFormLayout, QDialog, QDialogButtonBox,
    QGroupBox, QProgressBar,
)

from config import load_config, save_config
from subtitle_parser import (
    parse_subtitle_file, detect_language, SubtitleBlock,
    _read_text_file,
)
from ai_client import (
    split_into_chapters, translate_chapter_as_whole, check_chapter_length,
    ChapterPlan,
)
from chapter_splitter import (
    split_chapters_to_files, assign_blocks_to_chapters, ChapterFile,
    get_translation_source_blocks,
)
from video_splitter import (
    split_video_by_chapters, check_ffmpeg, VideoSegment,
)
from integrity_checker import (
    check_document_integrity, check_video_integrity, IntegrityReport,
)


# ============================================================
# 设置对话框
# ============================================================
class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("API 设置")
        self.setMinimumWidth(520)
        self.cfg = dict(cfg)

        layout = QFormLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        self.key_edit = QLineEdit(self.cfg.get("api_key", ""))
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("sk-...")

        self.url_edit = QLineEdit(self.cfg.get("base_url", "https://api.openai.com/v1"))
        self.url_edit.setPlaceholderText("https://api.openai.com/v1")

        self.model_edit = QLineEdit(self.cfg.get("model_name", "gpt-4o-mini"))
        self.model_edit.setPlaceholderText("例: gpt-4o-mini / deepseek-chat / claude-3-5-sonnet")

        self.hint_edit = QLineEdit(self.cfg.get("chapter_hint", ""))
        self.hint_edit.setPlaceholderText("可选,例: 请划分为 8 到 12 章")

        layout.addRow("API Key:", self.key_edit)
        layout.addRow("Base URL:", self.url_edit)
        layout.addRow("模型名:",  self.model_edit)
        layout.addRow("章节提示:", self.hint_edit)

        tip = QLabel(
            "支持任何 OpenAI 兼容接口(OpenAI、DeepSeek、Moonshot、自建网关等)。\n"
            "API Key 仅保存到本机用户目录下的 ~/.doc_video_splitter_config.json。\n"
            "如果某章过长导致翻译失败,可在「章节提示」里填\"请划分为 12-18 章\"等再次拆分。"
        )
        tip.setStyleSheet("color: #888; font-size: 11px;")
        tip.setWordWrap(True)
        layout.addRow(tip)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addRow(btns)

    def get_config(self) -> dict:
        self.cfg["api_key"] = self.key_edit.text().strip()
        self.cfg["base_url"] = self.url_edit.text().strip()
        self.cfg["model_name"] = self.model_edit.text().strip()
        self.cfg["chapter_hint"] = self.hint_edit.text().strip()
        return self.cfg


# ============================================================
# 工作线程: 文档拆分
# ============================================================
class DocSplitWorker(QThread):
    progress = pyqtSignal(str)
    progress_pct = pyqtSignal(int, int)
    # 流式进度: (当前阶段标签, 已累计字符数)
    stream_progress = pyqtSignal(str, int)
    # 长度预检失败: 用 length_warning 通知主线程, 主线程负责弹窗
    length_warning = pyqtSignal(str)
    finished_ok = pyqtSignal(list, list, str)  # plans, chapter_files, language
    failed = pyqtSignal(str)

    def __init__(self, subtitle_path: str, cfg: dict, output_dir: str,
                 plain_text_path: str | None = None):
        super().__init__()
        self.subtitle_path = subtitle_path
        self.cfg = cfg
        self.output_dir = output_dir
        self.plain_text_path = plain_text_path

    def run(self):
        try:
            # 1) 解析字幕
            self.progress.emit("正在解析字幕文件...")
            blocks = parse_subtitle_file(self.subtitle_path)
            language = detect_language(blocks)

            # 1b) 读取可选的纯文本辅助文件(用于帮 AI 判断语义边界)
            clean_text = ""
            if self.plain_text_path:
                try:
                    clean_text = _read_text_file(self.plain_text_path)
                    self.progress.emit(
                        f"已载入纯文本辅助文件({len(clean_text)} 字符),将用于辅助分章。"
                    )
                except Exception as e:
                    self.progress.emit(f"[提示] 纯文本辅助文件读取失败,将忽略: {e}")
                    clean_text = ""

            self.progress.emit(f"识别语言: {language},共 {len(blocks)} 段字幕。正在调用 AI 分析章节...")

            # 2) 调 AI 分章(流式,实时显示已接收字符数)
            stage_label = "分章"
            def chap_chunk_cb(acc: str, piece: str, label=stage_label):
                self.stream_progress.emit(label, len(acc))
            plans = split_into_chapters(
                blocks=blocks,
                api_key=self.cfg["api_key"],
                base_url=self.cfg["base_url"],
                model=self.cfg["model_name"],
                language=language,
                chapter_hint=self.cfg.get("chapter_hint", ""),
                clean_text=clean_text,
                on_chunk=chap_chunk_cb,
            )
            self.progress.emit(f"AI 划分出 {len(plans)} 章。")

            # 3) 长度预检(只在英文需要翻译时检查)
            #    注意: 选项 B 翻译会覆盖"核心段 + 前后重叠段",所以预检也用这个范围
            trans_groups = get_translation_source_blocks(blocks, plans)
            grouped_for_check = [trans_groups[p.chapter] for p in plans]
            if language == "英文":
                ok, msg = check_chapter_length(grouped_for_check, plans)
                if not ok:
                    self.length_warning.emit(msg)
                    return

            # 4) 翻译(英文字幕,整章一次性翻译,流式)
            #    选项 B: 翻译输入 = 核心段 + 前后重叠段,保证文档(含重叠)自洽
            translations = None
            if language == "英文":
                self.progress.emit("英文字幕,开始整章翻译(含重叠段)...")
                all_translations: dict = {}
                total = len(plans)
                for ci, plan in enumerate(plans, start=1):
                    group = trans_groups[plan.chapter]
                    self.progress.emit(
                        f"翻译第 {plan.chapter}/{total} 章 ({len(group)} 段): {plan.title}"
                    )
                    self.progress_pct.emit(ci - 1, total)
                    label = f"翻译 {ci}/{total} 章"
                    def trans_chunk_cb(acc: str, piece: str, label=label):
                        self.stream_progress.emit(label, len(acc))
                    text = translate_chapter_as_whole(
                        blocks=group,
                        chapter_title=plan.title,
                        api_key=self.cfg["api_key"],
                        base_url=self.cfg["base_url"],
                        model=self.cfg["model_name"],
                        on_chunk=trans_chunk_cb,
                    )
                    all_translations[plan.chapter] = text
                    self.progress_pct.emit(ci, total)
                translations = all_translations

            # 5) 写出文件
            self.progress.emit("正在写出章节文件...")
            chapter_files = split_chapters_to_files(
                blocks=blocks,
                plans=plans,
                output_dir=self.output_dir,
                translations=translations,
            )
            self.finished_ok.emit(plans, chapter_files, language)

        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(f"{e}\n\n{tb}")


# ============================================================
# 工作线程: 视频切割
# ============================================================
class VideoSplitWorker(QThread):
    progress = pyqtSignal(str)
    progress_pct = pyqtSignal(int, int)
    finished_ok = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, video_path: str, plans: List[ChapterPlan], output_dir: str,
                 subtitle_path: str | None = None):
        super().__init__()
        self.video_path = video_path
        self.plans = plans
        self.output_dir = output_dir
        self.subtitle_path = subtitle_path

    def run(self):
        try:
            # 重新解析字幕拿到 blocks,用于"智能重叠"(视频边界与文档一致地扩展到完整句子)
            blocks = None
            if self.subtitle_path:
                try:
                    blocks = parse_subtitle_file(self.subtitle_path)
                except Exception:
                    blocks = None  # 解析失败则退化为固定秒数重叠

            def cb(done, total, msg):
                self.progress.emit(msg)
                self.progress_pct.emit(done, total)
            segs = split_video_by_chapters(
                video_path=self.video_path,
                plans=self.plans,
                output_dir=self.output_dir,
                blocks=blocks,
                progress_cb=cb,
            )
            self.finished_ok.emit(segs)
        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(f"{e}\n\n{tb}")


# ============================================================
# 主窗口
# ============================================================
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("文档分割工具")
        self.resize(960, 720)

        self.cfg = load_config()

        # 业务状态
        self.subtitle_path: Optional[str] = None
        self.plain_text_path: Optional[str] = None   # 可选的纯文本辅助字幕
        self.video_path: Optional[str] = None
        self.plans: List[ChapterPlan] = []
        self.chapter_files: List[ChapterFile] = []
        self.video_segments: List[VideoSegment] = []
        self.detected_language: Optional[str] = None

        self.doc_output_dir = "split_output_cc"
        self.video_output_dir = "video_output_cc"

        self._build_ui()
        self._build_menu()
        self.statusBar().showMessage("就绪。请先点击「文件 → API 设置」配置 API。")

    # ---------- UI 构建 ----------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(20, 16, 20, 12)
        root.setSpacing(12)

        title = QLabel("文档分割工具")
        title.setStyleSheet("font-size: 20px; font-weight: 600; color: #222;")
        root.addWidget(title)

        subtitle = QLabel("按章节切分双语字幕与对应视频")
        subtitle.setStyleSheet("color: #888; font-size: 12px;")
        root.addWidget(subtitle)

        # ---- 文档区 ----
        doc_group = QGroupBox("文档")
        doc_layout = QVBoxLayout(doc_group)
        doc_layout.setSpacing(8)

        self.lbl_subtitle = QLabel("尚未选择字幕文件")
        self.lbl_subtitle.setStyleSheet("color: #555;")

        self.lbl_plain = QLabel("纯文本辅助文件: 未选择(可选)")
        self.lbl_plain.setStyleSheet("color: #888; font-size: 11px;")

        doc_btn_row = QHBoxLayout()
        self.btn_pick_sub = QPushButton("① 选择文件")
        self.btn_pick_plain = QPushButton("选择纯文本(可选)")
        self.btn_split_doc = QPushButton("② 拆分文件")
        self.btn_check_doc = QPushButton("③ 检查完整性")
        self.btn_split_doc.setEnabled(False)
        self.btn_check_doc.setEnabled(False)
        for b in (self.btn_pick_sub, self.btn_pick_plain, self.btn_split_doc, self.btn_check_doc):
            b.setMinimumHeight(34)
            doc_btn_row.addWidget(b)

        self.btn_pick_sub.clicked.connect(self.on_pick_subtitle)
        self.btn_pick_plain.clicked.connect(self.on_pick_plain_text)
        self.btn_split_doc.clicked.connect(self.on_split_doc)
        self.btn_check_doc.clicked.connect(self.on_check_doc)

        doc_layout.addWidget(self.lbl_subtitle)
        doc_layout.addWidget(self.lbl_plain)
        doc_layout.addLayout(doc_btn_row)
        root.addWidget(doc_group)

        # ---- 视频区 ----
        vid_group = QGroupBox("视频")
        vid_layout = QVBoxLayout(vid_group)
        vid_layout.setSpacing(8)

        self.lbl_video = QLabel("尚未选择视频文件")
        self.lbl_video.setStyleSheet("color: #555;")

        vid_btn_row = QHBoxLayout()
        self.btn_pick_video = QPushButton("④ 选择对应视频文件")
        self.btn_split_video = QPushButton("⑤ 按文稿章节分割视频")
        self.btn_check_video = QPushButton("⑥ 检查视频分割完整性")
        self.btn_split_video.setEnabled(False)
        self.btn_check_video.setEnabled(False)
        for b in (self.btn_pick_video, self.btn_split_video, self.btn_check_video):
            b.setMinimumHeight(34)
            vid_btn_row.addWidget(b)

        self.btn_pick_video.clicked.connect(self.on_pick_video)
        self.btn_split_video.clicked.connect(self.on_split_video)
        self.btn_check_video.clicked.connect(self.on_check_video)

        vid_layout.addWidget(self.lbl_video)
        vid_layout.addLayout(vid_btn_row)
        root.addWidget(vid_group)

        # ---- 进度条 ----
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(True)
        root.addWidget(self.progress_bar)

        # ---- 日志 ----
        log_label = QLabel("日志输出")
        log_label.setStyleSheet("color: #555; font-size: 12px; margin-top: 4px;")
        root.addWidget(log_label)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setStyleSheet(
            "QPlainTextEdit { background: #fafafa; border: 1px solid #e5e5e5; "
            "font-family: 'SF Mono', 'Menlo', 'Consolas', monospace; font-size: 12px; }"
        )
        root.addWidget(self.log, stretch=1)

        self.setStatusBar(QStatusBar())

        self.setStyleSheet("""
            QMainWindow { background: #ffffff; }
            QGroupBox {
                font-weight: 600;
                border: 1px solid #e5e5e5;
                border-radius: 6px;
                margin-top: 8px;
                padding-top: 14px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 4px;
                color: #444;
            }
            QPushButton {
                background: #f5f5f5;
                border: 1px solid #d5d5d5;
                border-radius: 5px;
                padding: 6px 10px;
                color: #333;
            }
            QPushButton:hover { background: #ececec; }
            QPushButton:pressed { background: #e0e0e0; }
            QPushButton:disabled { color: #aaa; background: #f8f8f8; }
        """)

    def _build_menu(self):
        mb = self.menuBar()
        m_file = mb.addMenu("文件")
        act_settings = QAction("API 设置...", self)
        act_settings.triggered.connect(self.on_open_settings)
        m_file.addAction(act_settings)

        act_open_out = QAction("打开输出文件夹", self)
        act_open_out.triggered.connect(self.on_open_outputs)
        m_file.addAction(act_open_out)

        m_file.addSeparator()
        act_quit = QAction("退出", self)
        act_quit.triggered.connect(self.close)
        m_file.addAction(act_quit)

    # ---------- 工具 ----------
    def log_line(self, s: str):
        self.log.appendPlainText(s)

    def set_status(self, s: str):
        self.statusBar().showMessage(s)
        self.log_line(s)

    def show_error(self, msg: str):
        QMessageBox.critical(self, "错误", msg)
        self.log_line(f"[错误] {msg}")

    def _api_ready(self) -> bool:
        if not self.cfg.get("api_key") or not self.cfg.get("base_url") or not self.cfg.get("model_name"):
            QMessageBox.warning(
                self, "需要配置 API",
                "请先在「文件 → API 设置」中填写 API Key、Base URL 和模型名。"
            )
            return False
        return True

    def _set_busy(self, busy: bool):
        for b in (self.btn_pick_sub, self.btn_pick_plain, self.btn_split_doc, self.btn_check_doc,
                  self.btn_pick_video, self.btn_split_video, self.btn_check_video):
            b.setEnabled(not busy and self._button_should_be_enabled(b))
        self.progress_bar.setVisible(busy)
        if not busy:
            self.progress_bar.setValue(0)

    def _button_should_be_enabled(self, btn) -> bool:
        if btn in (self.btn_pick_sub, self.btn_pick_plain, self.btn_pick_video):
            return True
        if btn is self.btn_split_doc:
            return self.subtitle_path is not None
        if btn is self.btn_check_doc:
            return bool(self.chapter_files)
        if btn is self.btn_split_video:
            return self.video_path is not None and bool(self.plans)
        if btn is self.btn_check_video:
            return bool(self.video_segments)
        return True

    def _refresh_buttons(self):
        self.btn_split_doc.setEnabled(self.subtitle_path is not None)
        self.btn_check_doc.setEnabled(bool(self.chapter_files))
        self.btn_split_video.setEnabled(self.video_path is not None and bool(self.plans))
        self.btn_check_video.setEnabled(bool(self.video_segments))

    # ---------- 菜单 ----------
    def on_open_settings(self):
        dlg = SettingsDialog(self.cfg, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg = dlg.get_config()
            save_config(self.cfg)
            self.set_status("API 设置已保存。")

    def on_open_outputs(self):
        path = Path(self.doc_output_dir).resolve()
        path.mkdir(parents=True, exist_ok=True)
        os.system(f'open "{path}"')

    # ---------- 步骤 ① 选择字幕 ----------
    def on_pick_subtitle(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择字幕文件", "",
            "字幕文件 (*.txt *.rtf);;所有文件 (*)"
        )
        if not f:
            return
        self.subtitle_path = f
        self.lbl_subtitle.setText(f"已选择: {f}")
        self.set_status(f"已选择字幕文件: {f}")
        # 换了字幕,清空之前选的纯文本辅助文件,避免张冠李戴
        self.plain_text_path = None
        self.lbl_plain.setText("纯文本辅助文件: 未选择(可选)")
        self.plans = []
        self.chapter_files = []
        self._refresh_buttons()

    # ---------- 可选: 选择纯文本辅助文件 ----------
    def on_pick_plain_text(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择纯文本字幕(无时间戳,可选)", "",
            "文本文件 (*.txt *.rtf);;所有文件 (*)"
        )
        if not f:
            return
        self.plain_text_path = f
        self.lbl_plain.setText(f"纯文本辅助文件: {f}")
        self.set_status(f"已选择纯文本辅助文件: {f}(分章时将作为语义参考)")

    # ---------- 步骤 ② 拆分文件 ----------
    def on_split_doc(self):
        if not self.subtitle_path:
            return
        if not self._api_ready():
            return

        sub_dir = Path(self.subtitle_path).parent
        out_dir = sub_dir / "split_output_cc"
        self.doc_output_dir = str(out_dir)

        self._set_busy(True)
        self.set_status("开始拆分文档(包含 AI 分章 + 翻译,请耐心等待)...")
        self.progress_bar.setRange(0, 0)

        self.doc_worker = DocSplitWorker(self.subtitle_path, self.cfg, self.doc_output_dir,
                                         plain_text_path=self.plain_text_path)
        self.doc_worker.progress.connect(self.set_status)
        self.doc_worker.progress_pct.connect(self._on_pct)
        self.doc_worker.stream_progress.connect(self._on_stream_progress)
        self.doc_worker.length_warning.connect(self._on_length_warning)
        self.doc_worker.finished_ok.connect(self._on_doc_done)
        self.doc_worker.failed.connect(self._on_doc_fail)
        self.doc_worker.start()

    def _on_pct(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(done)

    def _on_stream_progress(self, label: str, char_count: int):
        """流式接收时的轻量进度 — 只更新状态栏,节流(每 200ms 最多一次),
        避免每个 token 都触发界面重绘。"""
        import time as _time
        now = _time.time()
        last = getattr(self, "_last_stream_ui_ts", 0.0)
        if now - last < 0.2:
            return
        self._last_stream_ui_ts = now
        self.statusBar().showMessage(f"{label} · 已接收 {char_count} 字...")

    def _on_length_warning(self, msg: str):
        """章节过长预检失败,弹窗提示用户细分章节"""
        self._set_busy(False)
        QMessageBox.warning(self, "章节过长", msg)
        self.log_line("\n========== 章节过长,已暂停 ==========")
        self.log_line(msg)
        self.set_status("已暂停。请到「API 设置」调整章节提示后重新拆分。")

    def _on_doc_done(self, plans, chapter_files, language):
        self.plans = plans
        self.chapter_files = chapter_files
        self.detected_language = language
        self._set_busy(False)
        self._refresh_buttons()

        self.log_line("\n========== 拆分完成 ==========")
        self.log_line(f"输出目录: {self.doc_output_dir}")
        self.log_line(f"语言: {language}")
        self.log_line(f"共 {len(chapter_files)} 章:\n")
        # 展示每章: 核心段数 + 重叠段数 + 译文
        for cf in chapter_files:
            ov = cf.overlap_prev_count + cf.overlap_next_count
            self.log_line(
                f"  ✓ chapter{cf.chapter}.txt  [{cf.start_time} - {cf.end_time}]  "
                f"《{cf.title}》  (核心 {cf.core_block_count} 段"
                + (f", 重叠 {ov} 段" if ov else "")
                + (f", 译文 {cf.translation_chars} 字" if cf.has_translation else "")
                + ")"
            )
        self.log_line(f"\n  -> 路径: {self.doc_output_dir}\n")
        self.set_status(f"完成,共生成 {len(chapter_files)} 个章节文件。")

    def _on_doc_fail(self, err: str):
        self._set_busy(False)
        self.show_error(f"拆分失败:\n{err}")

    # ---------- 步骤 ③ 检查文档完整性 ----------
    def on_check_doc(self):
        if not self.chapter_files or not self.subtitle_path:
            return
        try:
            expect_translation = (self.detected_language == "英文")
            rep = check_document_integrity(
                self.subtitle_path,
                self.chapter_files,
                expect_translation=expect_translation,
            )
        except Exception as e:
            self.show_error(f"完整性检查失败: {e}")
            return
        self.log_line("\n========== 文档完整性检查 ==========")
        self.log_line(rep.to_text())
        self.set_status("文档完整性检查: " + ("通过 ✅" if rep.ok else "未通过 ❌"))

    # ---------- 步骤 ④ 选择视频 ----------
    def on_pick_video(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择视频文件", "",
            "视频文件 (*.mp4 *.mov *.mkv);;所有文件 (*)"
        )
        if not f:
            return
        self.video_path = f
        self.lbl_video.setText(f"已选择: {f}")
        self.set_status(f"已选择视频文件: {f}")
        self.video_segments = []
        self._refresh_buttons()

    # ---------- 步骤 ⑤ 切视频 ----------
    def on_split_video(self):
        if not self.video_path or not self.plans:
            QMessageBox.warning(self, "提示", "请先完成「拆分文件」,再切割视频。")
            return
        if not check_ffmpeg():
            QMessageBox.critical(
                self, "缺少 ffmpeg",
                "未找到 ffmpeg。请先在终端执行:\n\n    brew install ffmpeg\n\n安装后重启本程序。"
            )
            return

        vid_dir = Path(self.video_path).parent
        out_dir = vid_dir / "video_output_cc"
        self.video_output_dir = str(out_dir)

        self._set_busy(True)
        self.set_status("开始按章节切割视频...")
        self.progress_bar.setRange(0, len(self.plans))
        self.progress_bar.setValue(0)

        self.vid_worker = VideoSplitWorker(self.video_path, self.plans, self.video_output_dir,
                                           subtitle_path=self.subtitle_path)
        self.vid_worker.progress.connect(self.set_status)
        self.vid_worker.progress_pct.connect(self._on_pct)
        self.vid_worker.finished_ok.connect(self._on_vid_done)
        self.vid_worker.failed.connect(self._on_vid_fail)
        self.vid_worker.start()

    def _on_vid_done(self, segs):
        self.video_segments = segs
        self._set_busy(False)
        self._refresh_buttons()
        self.log_line("\n========== 视频切割完成 ==========")
        self.log_line(f"输出目录: {self.video_output_dir}")
        self.log_line(f"共 {len(segs)} 段:\n")
        for s in segs:
            self.log_line(f"  ✓ {Path(s.file_path).name}  (时长 {s.duration:.1f}s)")
        self.set_status(f"视频切割完成,共 {len(segs)} 段。")

    def _on_vid_fail(self, err: str):
        self._set_busy(False)
        self.show_error(f"视频切割失败:\n{err}")

    # ---------- 步骤 ⑥ 检查视频完整性 ----------
    def on_check_video(self):
        if not self.video_segments or not self.video_path:
            return
        try:
            rep = check_video_integrity(self.video_path, self.video_segments)
        except Exception as e:
            self.show_error(f"视频完整性检查失败: {e}")
            return
        self.log_line("\n========== 视频完整性检查 ==========")
        self.log_line(rep.to_text())
        self.set_status("视频完整性检查: " + ("通过 ✅" if rep.ok else "未通过 ❌"))


def main():
    app = QApplication(sys.argv)
    font = QFont()
    if sys.platform == "darwin":
        font.setFamily("PingFang SC")
    font.setPointSize(13)
    app.setFont(font)

    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
