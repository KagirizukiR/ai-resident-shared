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


# 固定事実（pinned facts）の分類。安全・禁止・約束・確定予約のように
# 鮮度階層の古さや文脈圧縮で落としてはならない事実だけを登録する。
# 分類の正本はこの配線契約であり、Edge（登録・抽出）とCore（圧縮・
# packet組立）の双方がここを参照する。
PINNED_FACT_CATEGORIES = ("safety", "prohibition", "promise", "reservation")


class PinnedFactsBudgetExceededError(ContextBudgetExceededError):
    """固定事実が文脈予算に収まらない。落として生成せず閉じるための例外。

    固定事実を切り捨て・脱落させて生成すると、アレルギー等の安全事実が
    無いまま通常運転の回答が出る実害方向の誤りになる。収まらない場合は
    生成自体を止め、運用側が固定事実を整理（統合・解除）してから再開する。
    数値メタデータ（件数・必要トークン・予算）だけを持ち、本文は持たない。
    運用通知はこのメタデータから機械生成する。
    """

    def __init__(self, message: str = "", *, pinned_lines: int = 0,
                 mandatory_tokens: int = 0,
                 budget_tokens: int = 0) -> None:
        super().__init__(message)
        self.pinned_lines = int(pinned_lines)
        self.mandatory_tokens = int(mandatory_tokens)
        self.budget_tokens = int(budget_tokens)

    def alert_metadata(self) -> dict:
        """運用通知用のメタデータ。本文・識別子を含まない。"""
        return {"resource": "pinned_facts",
                "count": self.pinned_lines,
                "mandatory_tokens": self.mandatory_tokens,
                "budget_tokens": self.budget_tokens}


class PinnedRegistrationBudgetExceededError(ValueError):
    """固定事実の登録上限（件数・文字数）超過。登録拒否で閉じる。

    既存の固定事実を追い出して空けることはしない。数値メタデータ
    だけを持ち、運用通知はここから機械生成する。ValueError の
    サブクラスであり、従来の登録拒否ハンドラがそのまま閉じる。
    """

    def __init__(self, message: str = "", *, count: int = 0,
                 limit: int = 0, resource: str = "pinned_facts") -> None:
        super().__init__(message)
        self.count = int(count)
        self.limit = int(limit)
        self.resource = resource

    def alert_metadata(self) -> dict:
        return {"resource": self.resource, "count": self.count,
                "mandatory_tokens": self.count,
                "budget_tokens": self.limit}


# 固定事実の確認質問テンプレート。Edgeが機械生成し、ゲートウェイは
# この定型に一致する文面だけへ機械署名する（自由文の署名代行をしない）。
# 引用部は候補本文の写しであり、改行と引用括弧は生成時に除去する。
_CONFIRM_PIN_PREFIX = "次の内容を常時有効な固定事実（"
_CONFIRM_PIN_MIDDLE = "）として登録してよいですか。「"
_CONFIRM_PIN_SUFFIX = "」よければ「登録してよい」と返信してください。"
_CONFIRM_UNPIN_PREFIX = "登録済みの固定事実（"
_CONFIRM_UNPIN_MIDDLE = "）はもう有効ではありませんか。「"
_CONFIRM_UNPIN_SUFFIX = ("」として解除してよい場合は"
                         "「解除してよい」と返信してください。")
MAX_CONFIRMATION_QUOTE_CHARS = 500


def _confirmation_quote(text: str) -> str:
    quote = " ".join(str(text).split())
    quote = quote.replace("「", "").replace("」", "").strip()
    return quote[:MAX_CONFIRMATION_QUOTE_CHARS]


def confirmation_prompt(category: str, text: str,
                        kind: str = "pin") -> str:
    """確認質問の定型文（機械生成。LLMに文面を考えさせない）。"""
    if category not in PINNED_FACT_CATEGORIES:
        raise ValueError(f"unknown pinned fact category: {category!r}")
    quote = _confirmation_quote(text)
    if not quote:
        raise ValueError("confirmation prompt needs quoted text")
    if kind == "unpin":
        return (_CONFIRM_UNPIN_PREFIX + category + _CONFIRM_UNPIN_MIDDLE
                + quote + _CONFIRM_UNPIN_SUFFIX)
    if kind != "pin":
        raise ValueError(f"unknown confirmation kind: {kind!r}")
    return (_CONFIRM_PIN_PREFIX + category + _CONFIRM_PIN_MIDDLE
            + quote + _CONFIRM_PIN_SUFFIX)


def is_confirmation_prompt(text: str) -> bool:
    """定型確認質問かどうかを機械判定する。自由文はFalse。"""
    if not isinstance(text, str) or "\n" in text:
        return False
    for prefix, middle, suffix in (
            (_CONFIRM_PIN_PREFIX, _CONFIRM_PIN_MIDDLE, _CONFIRM_PIN_SUFFIX),
            (_CONFIRM_UNPIN_PREFIX, _CONFIRM_UNPIN_MIDDLE,
             _CONFIRM_UNPIN_SUFFIX)):
        if not (text.startswith(prefix) and text.endswith(suffix)):
            continue
        rest = text[len(prefix):-len(suffix)]
        category, sep, quote = rest.partition(middle)
        if not sep or category not in PINNED_FACT_CATEGORIES:
            return False
        return (0 < len(quote) <= MAX_CONFIRMATION_QUOTE_CHARS
                and "「" not in quote and "」" not in quote)
    return False


# 確認質問probeの照合報告ack。Edgeで本人の定型回答が候補を確定した
# 直後、ack outbox経由でCoreへ返す。request_idは候補単位のprobe_id
# （probe_id_for_candidate）であり、提示の署名request_id
# （pinned-confirm-<candidate_id>-<提示回数>-<失敗回数>）とは衝突
# しない。運ぶのは候補番号と時刻だけであり、本文・宛先・回答者は
# 含めない。記録するか否かはCore側の設定（影武者期間だけ有効）が
# 決め、無効時はCoreが受け付けて捨てる（Edge側に第二の切替を置き
# 投入側と食い違わせない）。
PROBE_MATCHED_ACK_STATUS = "probe_matched"

# 影武者判断報告ack（第266波）。候補→自由意志→発話/沈黙/延期の
# 最終判断をEdgeが確定した直後、ack outbox経由でCoreへ返す。
# request_idは "shadow-decision:<判断ID>" で配送ackと衝突させず、
# metadataには kind / decision / reason_code / event_at /
# detected_at / guard_passed だけを運ぶ（本文・宛先・回答者は
# 含めない）。記録するか否かはCore側の単一設定
# （core.shadow_probe.enabled、既定false、対象tenantのみ）が決め、
# 無効時はCoreが受け付けて捨てる。Edge側に第二の切替は置かない
# （投入・照合・判断で有効化が食い違うと集計が黙って欠けるため）。
SHADOW_DECISION_ACK_STATUS = "shadow_decision"

# ops_shadow_decisions.kind の語彙（列挙で強制する正本）。
# candidate.kind（mention/reply/message/voice_transcript）と
# 定期生成kind（summary/long_note/persona_post）、将来の起動種別
# （keyword/schedule/event/reaction_*）と確認質問probeだけを許す。
# 未知kindは記録時点で拒否し、起動条件集計へ推定で振り分けない。
SHADOW_DECISION_KINDS = (
    "mention", "keyword", "schedule", "summary", "long_note",
    "persona_post", "reply", "message", "voice_transcript",
    "event", "reaction_add", "reaction_remove", "probe",
)

# 沈黙・延期・拒否の理由コード語彙（列挙で強制する正本）。
# 出所は自由意志・沈黙一次判定・guard・配送等の機械判定だけ
# であり、自由文は受け付けない。
# 空文字は「理由なし」（発話の通常完了等）として別に許す。
SHADOW_REASON_CODES = (
    # 自由意志・沈黙一次判定
    "addressed", "autonomous_drive", "internal_judgment",
    "scheduled_generation", "mechanical_classify",
    "no_reason_to_speak", "low_importance", "low_confidence",
    "weak_drive", "low_energy", "bot_author", "high_importance",
    "needs_judgment", "quiet_hours", "quiet",
    # guard・同意・安全系
    "frequency_limit", "consecutive_limit", "kill_switch",
    "channel_not_allowed", "consent_missing", "permission_missing",
    "unknown_action", "missing_idempotency_key", "expired",
    "text_length", "core_bad_signature", "bad_signature",
    # 生成・上限・基盤
    "output_validation_failed", "free_tier_exhausted",
    "llm_unavailable", "quota_exceeded", "authentication_failed",
    "contract_inactive", "emergency_stopped",
    "context_budget_exceeded", "pinned_facts_budget_exceeded",
    "gateway_rejected", "core_unavailable", "pending",
    "pending_dead_letter", "queue_full", "duplicate_request",
    "already_delivered", "delivery_failed",
    "activity_state_save_failed", "no_candidate", "no_context",
    "silence_no_post",
    "retry_cooldown",
)


# Edge側事象のescalation報告ack（第273波）。Core側では観測できない
# Edge検知事象（Gateway切断・候補抽出停止・Edge heartbeat送信劣化・
# 権限不足・Core到達不可・dead letter滞留・固定事実予算超過、および
# 第285波で追加したREST polling異常: rate limit停止・認証失敗停止・
# 検知遅れ上限超過）を、
# 状態遷移（active/resolved）のたびにack outbox経由でCoreへ返す。
# request_idは "edge-escalation:<事象ID>" で配送ack・判断報告と衝突
# させず、metadataには kind / state / reason_code / event_at だけを
# 運ぶ（本文・宛先・個人情報・件数・チャンネルIDは含めない）。
# 記録するか否かは判断報告と同じCore側単一設定
# （core.shadow_probe.enabled、既定false、対象tenantのみ）が決め、
# 無効時はCoreが受け付けて捨て台帳を作らない。Edge側に第二の切替は
# 置かない。kill switch・Core受信heartbeat劣化・上限はCore側で
# 既に観測できるためここへは含めない（二重追跡を作らない）。
EDGE_ESCALATION_ACK_STATUS = "edge_escalation"

# Edge側事象kindの語彙（列挙で強制する正本）。未知kindはCore記録
# 時点で拒否し、escalation台帳へ推定で振り分けない。
EDGE_ESCALATION_KINDS = (
    "gateway_disconnected",
    "candidate_extraction_stopped",
    "edge_heartbeat_degraded",
    "permission_missing",
    "core_unavailable",
    "dead_letter_backlog",
    "pinned_budget_exceeded",
    # REST polling異常（第285波、判断10未承認の暫定実装に付随）。
    # polling有効時だけ報告される。権限不足（403/404）は既存の
    # permission_missing を再利用し、新kindで二重追跡しない。
    # gateway_disconnected とも別事象として数える（polling有効時は
    # テキスト取り込みがpolling側へ切替わり、Gateway切断とpolling
    # 停止は影響範囲が違うため）。
    "rest_polling_rate_limited",
    "rest_polling_auth_failed",
    "rest_polling_degraded",
    # 更新manual_required通知接続（第319波）。監督入口がどちらでも
    # ない状態で終了し続ける事象と、保持整理の注意通知。発生・
    # 回復は active / resolved、保持整理は info 状態で運ぶ。
    # metadataには状態区分・版（from/to）・時刻・診断参照hash
    # だけを追加で運んでよい（本文・秘密値・実施者・理由自由文は
    # 運ばない）。記録可否は従来どおりCore側設定が決める。
    "update_manual_required",
    "update_snapshot_cleanup",
)

# 状態遷移の語彙。active=発生・継続開始、resolved=復帰・解消、
# info=追跡しない注意事象（保持整理など。escalation台帳へ入れず
# 注意通知としてだけ配送する。第319波）。
EDGE_ESCALATION_STATES = ("active", "resolved", "info")

# kindごとの理由コード語彙（列挙で強制する正本）。active報告は
# kindに対応する理由だけを許し、resolved報告は "recovered" だけを
# 許す。自由文・例外型名・件数は受け付けない。
EDGE_ESCALATION_REASON_CODES = {
    "gateway_disconnected": (
        "gateway_disconnected", "gateway_heartbeat_stale"),
    "candidate_extraction_stopped": (
        "pipeline_worker_stopped", "candidate_extraction_failed"),
    "edge_heartbeat_degraded": ("heartbeat_send_failed",),
    "permission_missing": ("permission_missing",),
    "core_unavailable": ("core_unavailable",),
    "dead_letter_backlog": ("dead_letter_backlog",),
    "pinned_budget_exceeded": ("pinned_facts_budget_exceeded",),
    # 429で即全停止し retry_after 経過後の周期で再開する（第285波）。
    "rest_polling_rate_limited": ("rate_limited",),
    # 401（unauthorized）/ @me 403（forbidden）で全停止し、再開は
    # トークン差し替え後の再起動だけ（自動再試行しない）。
    "rest_polling_auth_failed": ("unauthorized", "forbidden"),
    # 直近のpolling周期で検知遅れが上限（現行600秒）を超えた分が
    # あった（detection_delay_over_limit）、または5xx・通信失敗
    # による取得失敗が上限以上続いている（fetch_unavailable、
    # 第286波。失敗中は遅れ自体を測れないため継続時間で捕捉）。
    # 上限超も取得失敗も無い周期で解消する。
    "rest_polling_degraded": (
        "detection_delay_over_limit", "fetch_unavailable"),
    # manual_required発生（第319波）。詳細区分（どちらでもない
    # ファイル・スナップショット破損等）は診断参照hashの先で
    # 確認し、通知へは状態区分だけを運ぶ。
    "update_manual_required": ("manual_required",),
    "update_snapshot_cleanup": ("snapshot_cleanup",),
}
EDGE_ESCALATION_RESOLVED_REASON = "recovered"

# dead letter整理監査の要約報告ack（第275波）。監査行はEdge DB内で
# hash連鎖化し（前行hash＋行内容hash）、整理操作・verifyのたびに
# 要約だけをack outbox経由でCoreへ返す。request_idは
# "dead-letter-audit:<直近hash>:<監査件数>:<verify結果>:<報告時刻>"
# とし、同じ要約でも再報告は新しい観測としてCoreへ届ける
# （決定的IDで重複排除すると、監査末尾を切り捨てた後の再報告が
# 過去の同一要約と衝突して届かず、後退検知が成立しない）。metadataには audit_count / chained_count / legacy_count /
# head_hash / verify_code / event_at だけを運ぶ（監査本文・運用者名・
# 対象キー・滞留本文は含めない）。記録するか否かは判断報告・事象
# 報告と同じCore側単一設定（core.shadow_probe.enabled、既定false、
# 対象tenantのみ）が決め、無効時はCoreが受け付けて捨て台帳を
# 作らない。Edge側に第二の切替は置かない。Core台帳へ残った直近
# hash・件数が外部アンカーとなり、Edge側で監査末尾を切り捨てても
# 件数後退・同一件数でのhash不一致として検知できる。
DEAD_LETTER_AUDIT_ACK_STATUS = "dead_letter_audit"
DEAD_LETTER_AUDIT_REQUEST_PREFIX = "dead-letter-audit:"

# 監査verify結果の語彙（列挙で強制する正本）。ok=連鎖・旧行アンカー
# とも一致、tamper_detected=改竄・欠落・順序入替・アンカー不一致の
# いずれかを検知。未知値はCore記録時点で拒否する。
DEAD_LETTER_AUDIT_VERIFY_CODES = ("ok", "tamper_detected")


def probe_id_for_candidate(candidate_id: int) -> str:
    """確認質問候補のprobe_id。投入（提示要求）と照合（確定）で共通。"""
    return f"pinned-confirm-{int(candidate_id)}"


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
    # 判断理由コード（SHADOW_REASON_CODESの語彙、計測専用）。
    # 署名対象には含めず、Edgeは配送可否の判定に使わない。
    # 自由意志・沈黙一次判定の理由をEdge側の最終判断記録へ
    # 引き継ぐためだけの欄であり、本文は含まない。
    decision_reason: str = ""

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
    "GenerationKind",
    "MAX_CONFIRMATION_QUOTE_CHARS", "PINNED_FACT_CATEGORIES",
    "PinnedFactsBudgetExceededError", "PinnedRegistrationBudgetExceededError",
    "OutputValidationError", "QuotaExceededError",
    "PROBE_MATCHED_ACK_STATUS", "probe_id_for_candidate",
    "SHADOW_DECISION_ACK_STATUS", "SHADOW_DECISION_KINDS",
    "SHADOW_REASON_CODES",
    "EDGE_ESCALATION_ACK_STATUS", "EDGE_ESCALATION_KINDS",
    "EDGE_ESCALATION_STATES", "EDGE_ESCALATION_REASON_CODES",
    "EDGE_ESCALATION_RESOLVED_REASON",
    "confirmation_prompt", "is_confirmation_prompt",
    "Signals", "WireInstruction",
]
