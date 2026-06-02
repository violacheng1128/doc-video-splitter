"""
配置管理: 把 API key / base_url / model_name 存在用户目录下的 JSON 文件里,
程序启动时自动加载,界面上可修改并保存。
"""
import json
import os
from pathlib import Path

# 配置文件放在用户主目录下,跨程序运行保留
CONFIG_PATH = Path.home() / ".doc_video_splitter_config.json"

DEFAULT_CONFIG = {
    "api_key": "",
    "base_url": "https://api.openai.com/v1",   # OpenAI 兼容格式,改成自己的服务地址即可
    "model_name": "gpt-4o-mini",                # 用户自行填写
    "chapter_hint": "",                         # 章节数量提示,例如"请划分为 8-12 章"
    "last_output_dir": "",                      # 记住上次输出目录
}


def load_config() -> dict:
    """读取配置;不存在则返回默认值。"""
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # 补齐缺失字段(便于后续升级)
            for k, v in DEFAULT_CONFIG.items():
                cfg.setdefault(k, v)
            return cfg
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    """保存配置到磁盘。"""
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"保存配置失败: {e}")
