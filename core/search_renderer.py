"""Render numbered search candidates with a compact thumbnail-card grid.

Ported from astrbot_plugin_parser v2.3.0 core/renderer/search_renderer.py
(AGPL-3.0).  The host config and logger dependencies were replaced with
constructor arguments so this module can run without AstrBot or KiraAI imports.
新增/调整处用中文说明：字体解析、跨平台字体回退和文本截断均已适配插件环境。
"""

from __future__ import annotations

import asyncio
import html
import inspect
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True, slots=True)
class SearchCardTheme:
    """Visual settings for a search candidate card and its result grid."""

    card_width: int = 300
    card_height: int = 250
    thumbnail_height: int = 168
    margin: int = 16
    cards_per_row: int = 3
    font_size: int = 16
    corner_radius: int = 10
    background_color: str = "#f5f5f5"
    card_color: str = "#ffffff"
    thumbnail_background: str = "#000000"
    title_color: str = "#000000"
    subtitle_color: str = "#666666"
    overlay_text_color: str = "#ffffff"
    gradient_height: int = 40
    gradient_max_alpha: int = 180
    jpeg_quality: int = 70
    title_limit: int = 36
    title_line_length: int = 18
    title_left: int = 8
    title_top_gap: int = 8
    author_top_gap: int = 60
    play_count_left: int = 8
    overlay_bottom_gap: int = 20
    duration_right_gap: int = 60
    index_right_gap: int = 30
    index_bottom_gap: int = 20


def default_font_candidates() -> list[Path]:
    """按系统列出常见的中文无衬线字体，找不到时由调用方回退。"""
    candidates: list[Path] = []
    if os.name == "nt":
        windows_dir = Path(os.environ.get("WINDIR") or r"C:\Windows")
        fonts = windows_dir / "Fonts"
        candidates.extend(
            fonts / name
            for name in (
                "msyh.ttc",
                "msyhbd.ttc",
                "simhei.ttf",
                "simsun.ttc",
                "Deng.ttf",
            )
        )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/System/Library/Fonts/PingFang.ttc"),
                Path("/System/Library/Fonts/STHeiti Medium.ttc"),
                Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
                Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
                Path("/Library/Fonts/Arial Unicode.ttf"),
            ]
        )
    else:
        candidates.extend(
            [
                Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
                Path("/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            ]
        )
    return candidates

_THUMBNAIL_STAGE_ORDER = (
    "no_thumbnail",
    "safe_http",
    "download",
    "decode",
    "render",
    "write",
    "send",
)


def host_from_url(url: str) -> str:
    """只返回链接主机名，不把路径或查询串写入诊断。"""
    try:
        return urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        return ""


def sanitize_thumbnail_reason(value: object, *, limit: int = 240) -> str:
    """清理封面错误文本里的链接凭据/查询串，并按字符数截断。"""
    text = " ".join(str(value or "").split())
    if not text:
        return "未知错误"

    def _strip_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        scheme = raw.split(":", 1)[0]
        host = host_from_url(raw)
        return f"{scheme}://{host or '[已隐藏]'}/…"

    text = re.sub(r"https?://[^\s<>\"']+", _strip_url, text)
    text = re.sub(r"([?&][^=\s&]+)=([^\s&]*)", r"\1=…", text)
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


class ThumbnailLoadError(Exception):
    """封面加载失败的分阶段错误，供诊断汇总使用。"""

    def __init__(self, stage: str, reason: str, *, host: str = "") -> None:
        self.stage = str(stage or "download")
        self.reason = sanitize_thumbnail_reason(reason)
        self.host = str(host or "").strip()
        super().__init__(self.reason)


@dataclass(slots=True)
class SearchCardDiagnostics:
    """一次搜索候选图处理的封面与发送诊断汇总。"""

    candidate_count: int = 0
    covers_loaded: int = 0
    covers_failed: int = 0
    stage_counts: dict[str, int] = field(default_factory=dict)
    first_error: str = ""
    hosts: list[str] = field(default_factory=list)

    def record_cover_failure(
        self, stage: str, reason: object, *, host: str = ""
    ) -> None:
        self.covers_failed += 1
        self.record_failure(stage, reason, host=host)

    def record_failure(self, stage: str, reason: object, *, host: str = "") -> None:
        stage_key = str(stage or "unknown")
        clean_reason = sanitize_thumbnail_reason(reason)
        self.stage_counts[stage_key] = self.stage_counts.get(stage_key, 0) + 1
        if not self.first_error:
            self.first_error = f"{stage_key}: {clean_reason}"
        host_text = str(host or "").strip()
        if host_text and host_text not in self.hosts:
            self.hosts.append(host_text)

    @property
    def has_failures(self) -> bool:
        return bool(self.stage_counts)

    def format_summary(self, *, card_status: str = "not_sent") -> str:
        ordered = [
            stage for stage in _THUMBNAIL_STAGE_ORDER if stage in self.stage_counts
        ]
        ordered.extend(
            sorted(
                stage
                for stage in self.stage_counts
                if stage not in _THUMBNAIL_STAGE_ORDER
            )
        )
        stages = (
            ",".join(f"{stage}={self.stage_counts[stage]}" for stage in ordered)
            or "none"
        )
        hosts = ",".join(self.hosts) or "-"
        return (
            f"covers={self.covers_loaded}/{self.candidate_count} "
            f"covers_loaded={self.covers_loaded} covers_failed={self.covers_failed} "
            f"stages={stages} first_error={self.first_error or '-'} "
            f"hosts={hosts} card={card_status}"
        )


class SearchCandidateRenderer:
    """Render numbered search results as thumbnail cards."""

    MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024

    def __init__(
        self,
        *,
        cards_per_row: int = 3,
        theme: SearchCardTheme | None = None,
        font_path: str | Path = "",
        logger: Any = None,
    ) -> None:
        self.theme = theme or SearchCardTheme(cards_per_row=max(1, int(cards_per_row)))
        self._font_source = str(font_path) if font_path else ""
        self._font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None
        self._logger = logger

    def _debug(self, message: str, *args: Any) -> None:
        debug = getattr(self._logger, "debug", None)
        if callable(debug):
            debug(message, *args)

    def _warning(self, message: str, *args: Any) -> None:
        warning = getattr(self._logger, "warning", None)
        if callable(warning):
            warning(message, *args)

    def _load_font(self) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        """Load an explicit or system CJK font with a Pillow default fallback."""
        if self._font is not None:
            return self._font
        size = self.theme.font_size
        candidates: list[Path] = []
        if self._font_source:
            candidates.append(Path(self._font_source).expanduser())
        candidates.extend(default_font_candidates())
        last_error: Exception | None = None
        for path in candidates:
            try:
                if path.is_file():
                    self._font = ImageFont.truetype(str(path), size)
                    return self._font
            except (OSError, ValueError) as exc:
                last_error = exc
                continue
        try:
            # Pillow 10.1+ 支持按字号创建默认字体；旧版退回 load_default()。
            self._font = ImageFont.load_default(size=size)
        except TypeError:
            self._font = ImageFont.load_default()
        self._debug(
            "No usable CJK font found, using Pillow default font: %s",
            last_error or "none found",
        )
        return self._font

    async def render(
        self,
        results: list[Any],
        *,
        thumbnail_loader: Callable[[Any], Any],
    ) -> bytes:
        """将搜索候选渲染为带编号的 RGB JPEG 拼图。

        有封面的卡片保留缩略图；缺失或加载失败的封面不画灰色占位区，
        对应卡片改为纯文字卡片。即使所有封面都失败，也会生成并返回拼图。

        Args:
            results: 按展示和选择顺序排列的搜索结果。
            thumbnail_loader: 返回封面 Path（或可等待得到 Path），没有可用封面时返回 None。

        Returns:
            包含编号候选卡片的 JPEG 字节。
        """
        diagnostics = SearchCardDiagnostics(candidate_count=len(results))
        return await self.render_with_diagnostics(
            results,
            thumbnail_loader=thumbnail_loader,
            diagnostics=diagnostics,
        )

    async def render_with_diagnostics(
        self,
        results: list[Any],
        *,
        thumbnail_loader: Callable[[Any], Any],
        diagnostics: SearchCardDiagnostics | None = None,
    ) -> bytes:
        """渲染编号候选卡片，并按阶段记录封面加载失败诊断。

        没有封面的候选画成纯文字卡片，不画灰色占位块；封面失败只记录诊断，
        不会阻止拼图生成或发送。

        Args:
            results: 按展示和选择顺序排列的搜索结果。
            thumbnail_loader: 返回封面 Path（或可等待得到 Path），没有可用封面时返回 None。
            diagnostics: 可选的诊断汇总对象，用于累加封面成功和失败数量。

        Returns:
            JPEG 字节；结果列表为空时抛出 ValueError。
        """
        if not results:
            raise ValueError("Search results are empty")
        report = diagnostics if diagnostics is not None else SearchCardDiagnostics()
        report.candidate_count = len(results)
        covers: dict[int, Image.Image] = {}
        thumbnail_indices = [
            index
            for index, result in enumerate(results)
            if str(getattr(result, "thumbnail", "") or "").strip()
        ]
        failures: dict[int, tuple[str, str, str]] = {}
        if thumbnail_indices:
            semaphore = asyncio.Semaphore(8)

            async def load_cover(index: int, result: Any) -> None:
                url = str(getattr(result, "thumbnail", "") or "").strip()
                host = host_from_url(url)
                try:
                    async with semaphore:
                        loaded = thumbnail_loader(result)
                        if inspect.isawaitable(loaded):
                            loaded = await loaded
                except ThumbnailLoadError as exc:
                    failures[index] = (exc.stage, exc.reason, exc.host or host)
                    return
                except Exception as exc:  # noqa: BLE001 - 缩略图失败时改为纯文字卡片
                    failures[index] = (
                        "download",
                        sanitize_thumbnail_reason(f"{type(exc).__name__}: {exc}"),
                        host,
                    )
                    return
                if loaded is None:
                    failures[index] = (
                        "no_thumbnail",
                        "缩略图加载器没有返回文件",
                        host,
                    )
                    return
                try:
                    path = Path(loaded)
                    if path.stat().st_size > self.MAX_THUMBNAIL_BYTES:
                        failures[index] = (
                            "decode",
                            "Thumbnail exceeds the size limit",
                            host,
                        )
                        return
                    with Image.open(path) as image:
                        covers[index] = image.convert("RGB")
                except Exception as exc:  # noqa: BLE001 - 解码失败时改为纯文字卡片
                    failures[index] = (
                        "decode",
                        sanitize_thumbnail_reason(f"{type(exc).__name__}: {exc}"),
                        host,
                    )

            await asyncio.gather(
                *(load_cover(index, results[index]) for index in thumbnail_indices)
            )
        for index in range(len(results)):
            if index in covers:
                continue
            if index not in thumbnail_indices:
                report.record_cover_failure("no_thumbnail", "候选没有缩略图地址")
                continue
            stage, reason, host = failures.get(
                index, ("download", "缩略图没有加载成功", "")
            )
            report.record_cover_failure(stage, reason, host=host)
        report.covers_loaded = len(covers)
        report.covers_failed = len(results) - len(covers)

        font = self._load_font()
        theme = self.theme
        rows: list[Image.Image] = []
        for offset in range(0, len(results), theme.cards_per_row):
            row_results = results[offset : offset + theme.cards_per_row]
            rendered_cards = [
                self._draw_card(
                    result,
                    offset + column + 1,
                    covers.get(offset + column),
                    font=font,
                )
                for column, result in enumerate(row_results)
            ]
            inner_height = max(card.height for card in rendered_cards)
            row = Image.new(
                "RGBA",
                (
                    theme.cards_per_row * theme.card_width
                    + (theme.cards_per_row + 1) * theme.margin,
                    inner_height + 2 * theme.margin,
                ),
                theme.background_color,
            )
            for column, card in enumerate(rendered_cards):
                x = theme.margin + column * (theme.card_width + theme.margin)
                # 纯文字卡片比带封面卡片矮，统一靠行底部对齐并填行背景。
                y = theme.margin + inner_height - card.height
                row.paste(card, (x, y), card)
            rows.append(row)

        canvas = Image.new(
            "RGBA",
            (rows[0].width, sum(row.height for row in rows)),
            theme.background_color,
        )
        y_offset = 0
        for row in rows:
            canvas.paste(row, (0, y_offset), row)
            y_offset += row.height

        final_image = Image.new("RGB", canvas.size, theme.background_color)
        final_image.paste(canvas, mask=canvas.getchannel("A"))
        buffer = BytesIO()
        final_image.save(buffer, format="JPEG", quality=theme.jpeg_quality)
        return buffer.getvalue()

    @staticmethod
    def _clean_text(value: Any) -> str:
        text = html.unescape(re.sub(r"<[^>]*>", "", str(value or "")))
        return " ".join(text.split())

    @staticmethod
    def _ellipsize(
        draw: ImageDraw.ImageDraw,
        text: str,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        max_width: float,
    ) -> str:
        """按像素宽度截断单行文字并补省略号。"""
        text = " ".join(str(text or "").split())
        if not text or draw.textlength(text, font=font) <= max_width:
            return text
        ellipsis = "..."
        truncated = text
        while truncated and (
            draw.textlength(truncated + ellipsis, font=font) > max_width
        ):
            truncated = truncated[:-1]
        return (truncated.rstrip() + ellipsis) if truncated else ellipsis

    @classmethod
    def _split_title(
        cls,
        draw: ImageDraw.ImageDraw,
        text: str,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        max_width: float,
        limit: int,
    ) -> tuple[str, str]:
        """把标题限制在最多两行，超出按像素宽度截断。"""
        clean = cls._clean_text(text)
        if len(clean) > limit:
            clean = clean[:limit].rstrip() + "..."
        if draw.textlength(clean, font=font) <= max_width:
            return clean, ""
        cut = len(clean)
        while cut > 1 and draw.textlength(clean[:cut], font=font) > max_width:
            cut -= 1
        first = clean[:cut].rstrip()
        rest = cls._ellipsize(draw, clean[cut:].lstrip(), font, max_width)
        return first, rest

    def _draw_card(
        self,
        result: Any,
        index: int,
        cover: Image.Image | None,
        *,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None,
    ) -> Image.Image:
        theme = self.theme
        font = font or self._load_font()
        # 无封面卡片去掉整块缩略图区域，变成纯文字卡片，不画灰色占位块。
        card_height = (
            theme.card_height
            if cover is not None
            else max(1, theme.card_height - theme.thumbnail_height)
        )
        content_offset_y = 0 if cover is not None else -theme.thumbnail_height
        card = Image.new(
            "RGBA", (theme.card_width, card_height), theme.card_color
        )
        draw = ImageDraw.Draw(card)
        if cover is not None:
            thumbnail = self._fit_thumbnail(
                cover,
                theme.card_width,
                theme.thumbnail_height,
                theme.thumbnail_background,
            )
            card.paste(thumbnail, (0, 0))

            alpha = Image.new("L", (theme.card_width, theme.gradient_height), 0)
            gradient_draw = ImageDraw.Draw(alpha)
            for y in range(theme.gradient_height):
                value = int(theme.gradient_max_alpha * (y / theme.gradient_height))
                gradient_draw.line([(0, y), (theme.card_width, y)], fill=value)
            overlay = Image.new(
                "RGBA", (theme.card_width, theme.gradient_height), "black"
            )
            overlay.putalpha(alpha)
            card.paste(
                overlay,
                (0, theme.thumbnail_height - theme.gradient_height),
                overlay,
            )
            draw = ImageDraw.Draw(card)
            overlay_y = theme.thumbnail_height - theme.overlay_bottom_gap
            draw.text(
                (theme.play_count_left, overlay_y),
                self._format_count(result.play_count),
                font=font,
                fill=theme.overlay_text_color,
            )
            duration_text = str(result.duration or "0:00")
            draw.text(
                (
                    theme.card_width - theme.duration_right_gap,
                    overlay_y,
                ),
                duration_text,
                font=font,
                fill=theme.overlay_text_color,
            )

        content_width = theme.card_width - theme.title_left * 2
        title_line_1, title_line_2 = self._split_title(
            draw,
            result.title,
            font,
            content_width,
            theme.title_limit,
        )
        title_y = theme.thumbnail_height + theme.title_top_gap + content_offset_y
        line_height = theme.font_size + 4
        draw.text(
            (theme.title_left, title_y),
            title_line_1,
            font=font,
            fill=theme.title_color,
        )
        if title_line_2:
            draw.text(
                (theme.title_left, title_y + line_height),
                title_line_2,
                font=font,
                fill=theme.title_color,
            )

        subtitle_source = (
            str(result.subtitle or "").strip()
            or str(result.author or "").strip()
            or "-"
        )
        subtitle = self._ellipsize(
            draw,
            self._clean_text(subtitle_source),
            font,
            max(
                1,
                theme.card_width - theme.title_left - 8 - theme.index_right_gap,
            ),
        )
        draw.text(
            (
                theme.title_left,
                theme.thumbnail_height + theme.author_top_gap + content_offset_y,
            ),
            subtitle,
            font=font,
            fill=theme.subtitle_color,
        )

        index_text = str(index)
        index_width = draw.textlength(index_text, font=font)
        draw.text(
            (
                theme.card_width - theme.index_right_gap - index_width,
                card_height - theme.index_bottom_gap - theme.font_size + 4,
            ),
            index_text,
            font=font,
            fill=theme.subtitle_color,
        )

        mask = Image.new("L", card.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, theme.card_width, card_height),
            radius=theme.corner_radius,
            fill=255,
        )
        card.putalpha(mask)
        return card

    @staticmethod
    def _fit_thumbnail(
        image: Image.Image,
        width: int,
        height: int,
        background: str,
    ) -> Image.Image:
        thumbnail = image.convert("RGB").copy()
        thumbnail.thumbnail((width, height), Image.Resampling.LANCZOS)
        fitted = Image.new("RGB", (width, height), background)
        x = (width - thumbnail.width) // 2
        y = (height - thumbnail.height) // 2
        fitted.paste(thumbnail, (x, y))
        return fitted

    @staticmethod
    def _format_count(count: Any) -> str:
        try:
            value = int(count or 0)
        except (TypeError, ValueError):
            value = 0
        if value >= 10000:
            return f"{value / 10000:.1f}" + chr(0x4E07)
        if value >= 1000:
            return f"{value / 1000:.1f}k"
        return str(value)
