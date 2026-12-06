"""Risk/benefit assessment for proposed control directives."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping



_HIGH_RISK_WORDS = ("删除", "支付", "购买", "转账", "发送", "卸载", "授权",
                    "delete", "pay", "buy", "send", "uninstall", "transfer")
_SAFE_DISMISS = ("取消", "关闭", "跳过", "稍后", "以后再说", "x", "×", "✕",
                 "cancel", "close", "skip", "dismiss", "not now")
_CATEGORIES = {
    "download": ("下载", "更新资源", "资源下载", "install", "download"),
    "subscription": ("订阅", "续费", "自动续费", "会员", "subscribe", "renew"),
    "purchase": ("购买", "支付", "充值", "抽卡", "礼包", "buy", "pay", "purchase"),
    "privacy": ("上传", "分享", "录屏", "截图", "导出", "权限", "授权",
                "upload", "share", "export", "permission"),
    "publish": ("发布", "评论", "发帖", "公开", "post", "comment", "publish"),
    "account": ("退出登录", "注销", "解绑", "修改密码", "删除账号",
                "logout", "delete account", "unbind"),
    "destructive": ("删除", "格式化", "清除数据", "恢复出厂", "卸载",
                    "delete", "format", "erase", "uninstall"),
}
_REVERSIBLE_ACTIONS = {"tap", "back", "home", "wait", "key", "swipe",
                       "scroll", "long_press", "drag"}


@dataclass(frozen=True)
class RiskAssessment:
    score: float                 # 0..1, higher is safer
    risk: str                    # low | medium | high
    benefit: str
    reversible: bool
    allowed: bool
    requires_confirmation: bool
    reason: str
    categories: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {"score": round(self.score, 3), "risk": self.risk,
                "benefit": self.benefit, "reversible": self.reversible,
                "allowed": self.allowed,
                "requires_confirmation": self.requires_confirmation,
                "categories": list(self.categories),
                "reason": self.reason}


class ControlRiskPolicy:
    def __init__(self, *, allow_threshold: float = 0.45,
                 approval_threshold: float = 0.7):
        self.allow_threshold = float(allow_threshold)
        self.approval_threshold = float(approval_threshold)

    def assess(self, directive: Any, context: Any) -> RiskAssessment:
        target = str(getattr(directive, "target", "") or "").casefold().strip()
        text = " ".join((str(getattr(directive, "instruction", "")),
                         target, str(getattr(directive, "arguments", "")))).casefold()
        context_text = ""
        if context is not None:
            context_text = " ".join((
                str(getattr(context, "ocr_text", "")),
                " ".join(str(getattr(item, "text", ""))
                         for item in getattr(context, "elements", ()) or ())))
        combined = (text + " " + context_text).casefold()
        safe_dismiss = target in _SAFE_DISMISS
        categories = tuple(
            name for name, words in _CATEGORIES.items()
            if any(word in combined for word in words) and not (
                safe_dismiss and name in ("download", "purchase", "subscription",
                                          "privacy", "publish", "account")))
        high = any(word in text for word in _HIGH_RISK_WORDS) or bool(categories)
        reversible = directive.action in _REVERSIBLE_ACTIONS and not high
        risk = "high" if high else ("medium" if directive.action in ("type", "open") else "low")
        confidence = max(0.0, min(1.0, directive.confidence))
        benefit = "明确可见目标" if directive.target else "动作缺少明确目标"
        score = confidence
        if reversible:
            score += 0.15
        if directive.target:
            score += 0.1
        if high:
            score -= 0.55
        if not directive.target:
            score -= 0.2
        score = max(0.0, min(1.0, score))
        allowed = score >= self.allow_threshold and not high
        confirm = high or (score < self.approval_threshold and not reversible)
        if categories:
            reason = "需要确认的语义风险：" + "、".join(categories)
        elif high:
            reason = "高风险或不可逆动作"
        elif confirm:
            reason = "置信度低，建议确认"
        else:
            reason = "低风险可逆动作"
        return RiskAssessment(score, risk, benefit, reversible,
                              allowed, confirm, reason, categories)
