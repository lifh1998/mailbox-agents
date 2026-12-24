"""独立创建存储驱动时的默认装配。注入其他实现时不加载 AgentScope。"""

from core.contracts.checkpoints import Checkpoints


def default_checkpoints() -> Checkpoints:
    from core.sdk.checkpoints import AgentScopeCheckpoints

    return AgentScopeCheckpoints()
