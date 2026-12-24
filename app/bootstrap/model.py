"""本地应用的百炼模型工厂。"""

import os

from agentscope.model import DashScopeChatModel
from openai import DefaultAsyncHttpxClient

from app.settings import DASHSCOPE_SECRET, DEFAULT_MODEL

from .credentials import load_credential


def build_model() -> DashScopeChatModel:
    credential = load_credential()
    model_name = os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL)
    direct = os.getenv("STUDY_DASHSCOPE_DIRECT", "1" if DASHSCOPE_SECRET.is_file() else "0") == "1"
    # trust_env=False 让 httpx 忽略系统代理环境变量（HTTP_PROXY 等），
    # 百炼国内端点直连通常更快更稳；需要走代理时设 STUDY_DASHSCOPE_DIRECT=0。
    client_kwargs = {"http_client": DefaultAsyncHttpxClient(trust_env=False)} if direct else None
    return DashScopeChatModel(
        credential=credential,
        model=model_name,
        # 使用框架对纯文本超长输出的有限续写。不会重放工具调用。
        max_continuations=1,
        parameters=DashScopeChatModel.Parameters(
            # 只对默认模型关闭思考模式以降低延迟；换其他模型时不干预其默认行为
            thinking_enable=False if model_name == DEFAULT_MODEL else None,
        ),
        client_kwargs=client_kwargs,
    )
