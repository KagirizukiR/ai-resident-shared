"""shared.channel: チャンネル用途の語彙と検証（Core/Edge共有契約）。

チャンネルごとの用途はEdge設定の [[edge.channels]] purpose が正本で、
許容値は CHANNEL_PURPOSES に限る。用途の語彙はCore側の初期化
（tools.init_customer）とEdge側の起動前チェックの両方が使うため、
どちらか一方のツリーへ置かず共有契約としてここに置く。

人格文・口調・禁止事項はここへ入れない。人格はCore設定の
[persona] 節だけが正本であり、Edge配布物へ人格を持ち込まない
（core.persona が所有する）。
"""
from __future__ import annotations

# チャンネル用途の許容値。用途を増やす時はここへ足し、初期化検査・
# 起動前チェック・設定雛形を同時に更新する（自由文にすると表記揺れで
# 分岐できない）。
CHANNEL_PURPOSES = (
    "fan_chat",        # ファンコミュニティの雑談・交流
    "announcements",   # お知らせ・案内
    "onboarding",      # 新規参加者の案内
    "voice_chat",      # 音声チャンネルでの交流
    "event_guide",     # イベント案内・進行補助
    "support",         # 質問対応
    "general",         # 上記に当てはまらない一般用途
)


class ChannelPurposeError(ValueError):
    pass


def validate_channel_purpose(channel: dict) -> str:
    """チャンネル設定の purpose を検証して返す。欠落・未知値は失敗。"""
    purpose = channel.get("purpose") if isinstance(channel, dict) else None
    if purpose not in CHANNEL_PURPOSES:
        raise ChannelPurposeError(
            f"channel purpose must be one of "
            f"{', '.join(CHANNEL_PURPOSES)}: {purpose!r}")
    return str(purpose)


def channel_purposes(channels: object) -> dict[str, str]:
    """チャンネル設定一覧を検証し {channel_id: purpose} を返す。

    channel_id の欠落・重複も失敗する（用途の対応が曖昧なまま
    起動・初期化させない）。
    """
    if not isinstance(channels, (list, tuple)) or not channels:
        raise ChannelPurposeError(
            "edge.channels must contain at least one channel")
    purposes: dict[str, str] = {}
    for channel in channels:
        if not isinstance(channel, dict) or not channel.get("channel_id"):
            raise ChannelPurposeError(
                f"edge.channels entry must have channel_id: {channel!r}")
        channel_id = str(channel["channel_id"])
        if channel_id in purposes:
            raise ChannelPurposeError(
                f"duplicate channel_id in edge.channels: {channel_id}")
        purposes[channel_id] = validate_channel_purpose(channel)
    return purposes


__all__ = ["CHANNEL_PURPOSES", "ChannelPurposeError",
           "channel_purposes", "validate_channel_purpose"]
