"""AgentScope 检查点边界。存储驱动只保管字符串和所属会话。"""

from agentscope.state import AgentState


class StateCodec:
    """沿用已有 SDK JSON 格式；在这里集中处理将来的格式升级与身份复核。"""

    @staticmethod
    def encode(state: AgentState) -> str:
        return state.model_dump_json()

    @staticmethod
    def decode(data: str, session_id: str) -> AgentState:
        state = AgentState.model_validate_json(data)
        if state.session_id != session_id:
            raise ValueError("检查点与请求的角色会话不匹配。")
        return state
