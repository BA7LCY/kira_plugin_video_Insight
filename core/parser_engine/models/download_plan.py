"""描述解析器准备如何下载媒体。"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DownloadBackend = Literal["http", "yt_dlp"]
DownloadMerge = Literal["none", "mux_av"]
DownloadKind = Literal["video", "audio", "image", "cover", "file", "media"]


@dataclass(frozen=True, slots=True)
class DownloadTrack:
    """下载计划中的一条媒体流或文件。

    Args:
        kind: 媒体类型，例如视频、音频、封面或文件。
        url: 首选地址。
        backup_urls: 同一媒体的备用地址，按尝试顺序排列。
        headers: 请求头，可包含 Cookie 等凭据，不得写入日志。
        file_name: 显式文件名（可带相对于缓存根目录的子路径）；未提供时按地址生成。
        default_suffix: 无法从地址或响应识别后缀时使用的后缀。
        max_size: 单条流的字节上限；None 表示使用计划或配置上限。
        expected_size: 已知的字节数，未探测时为 None。
        duration: 媒体时长（秒），未知时为 None。
        max_duration: 允许的最大时长（秒），未知或未限制时为 None。
        options: 下载器专用选项，例如 yt-dlp 的格式或 Cookie 文件。
    """

    kind: DownloadKind | str
    url: str
    backup_urls: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)
    file_name: str | None = None
    default_suffix: str = ""
    max_size: int | None = None
    expected_size: int | None = None
    duration: float | None = None
    max_duration: float | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.url:
            raise ValueError("A download track requires a URL")


@dataclass(frozen=True, slots=True)
class DownloadPlan:
    """一次下载任务的完整说明：媒体流、输出、合并方式和限制。"""

    tracks: tuple[DownloadTrack, ...]
    output_path: Path
    backend: DownloadBackend = "http"
    merge: DownloadMerge = "none"
    max_size: int | None = None
    retries: int = 0
    check_total_size: bool = False
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.tracks:
            raise ValueError("A download plan requires at least one track")
        if self.merge == "mux_av" and len(self.tracks) != 2:
            raise ValueError("A mux_av plan requires exactly two tracks")
        if self.retries < 0:
            raise ValueError("Download retries cannot be negative")
