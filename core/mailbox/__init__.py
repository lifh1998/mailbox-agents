"""投递策略与事务内协作。SDK 工具只负责提交用户意图。"""

from .delivery import MailboxDelivery, OutgoingMail

__all__ = ["MailboxDelivery", "OutgoingMail"]
