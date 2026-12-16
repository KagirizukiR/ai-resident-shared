"""shared.wire: Edge⇔ゲートウェイ間の配線契約。

クライアント側（顧客VMへ配布する側）とサーバ側の双方が依存する
受け渡し型とエラーだけを持つ葉モジュール。判断・生成・上限などの
業務ロジックも、保存stateも持たない。配布物へ含めてよいのは
この契約までであり、サーバ側の実装識別子はここへ持ち込まない。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from shared.signing import signing_payload


class GenerationKind(str, Enum):
    CLASSIFY = "classify"
    SUMMARY = "summary"
    REPLY = "reply"
    ONBOARDING = "onboarding"
    PERSONA_POST = "persona_post"
    LONG_NOTE = "long_note"
    CORE_JUDGMENT = "core_judgment"


class Action(str, Enum):
    SPEAK = "speak"
    SILENCE = "silence"
    DEFER = "defer"


class GatewayError(Exception):
    """ゲートウェイ側の想定内拒否の基底。クライアントは投稿せず閉じる。"""


class AuthenticationError(GatewayError):
    pass


class ContractInactiveError(GatewayError):
    pass


class EmergencyStopError(GatewayError):
    pass


class QuotaExceededError(GatewayError):
    pass


class ContextBudgetExceededError(GatewayError):
    pass


class OutputValidationError(GatewayError):
    pass


@dataclass(frozen=True)
class Signals:
    """数値・真偽だけの候補信号。会話本文は受け取らない。"""

    mentioned: bool = False
    is_reply: bool = False
    hours_since_activity: float = 0.0
    consecutive_posts: int = 0
    importance: float = 0.5  # 0.0..1.0、Edge機械層が供給する
    escalate_reply: bool = False


@dataclass(frozen=True)
class WireInstruction:
    """ゲートウェイからEdgeへ返る署名付き指示（要求単位の一時物）。

    ``text`` はこの要求の配送本文だけであり、保存対象ではない。
    署名は shared.signing の共通正規化表現に対するもので、
    Edge側がそのまま直接検証する。
    """

    tenant_id: str
    request_id: str
    action: Action
    destination: str
    text: str
    expires_at: float
    signature: str
    model: str
    estimated_yen: float
    instruction_id: str = ""
    idempotency_key: str = ""
    delivery_action: str = "silence"
    reply_to: str | None = None

    def payload(self) -> dict:
        """署名対象の共通正規化表現。Edge側と同一である。"""
        return signing_payload(
            tenant_id=self.tenant_id,
            instruction_id=self.instruction_id,
            idempotency_key=self.idempotency_key,
            core_action=self.action.value,
            delivery_action=self.delivery_action,
            destination=self.destination,
            reply_to=self.reply_to,
            text=self.text,
            expires_at=self.expires_at,
            model=self.model,
            estimated_yen=self.estimated_yen,
        )


__all__ = [
    "Action", "AuthenticationError", "ContextBudgetExceededError",
    "ContractInactiveError", "EmergencyStopError", "GatewayError",
    "GenerationKind", "OutputValidationError", "QuotaExceededError",
    "Signals", "WireInstruction",
]
