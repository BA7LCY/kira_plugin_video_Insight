"""视频时间段上下文提示的离线测试。"""

from __future__ import annotations

from video_insight_plugin.core.vision import build_prompt


def test_build_prompt_includes_trusted_video_context():
    prompt = build_prompt(
        "这一段里发生了什么？",
        context="本次输入是按顺序拼接的片段：第 1 段：2–4 秒；第 2 段：8–9 秒。",
    )
    assert "<video_context>" in prompt
    assert "第 1 段：2–4 秒" in prompt
    assert "<question>这一段里发生了什么？</question>" in prompt
    assert "不是用户的问题" in prompt


def test_build_prompt_without_context_stays_unchanged():
    prompt = build_prompt("总结重点")
    assert "<video_context>" not in prompt
    assert "<question>总结重点</question>" in prompt
    default_prompt = build_prompt()
    assert "总结重点" not in default_prompt
    assert "请概括这段视频" in default_prompt
