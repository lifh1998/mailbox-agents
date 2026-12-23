"""复用宿主已有的百炼兼容客户端。由宿主管理连接和鉴权。"""

import math

from openai import AsyncOpenAI


class DashScopeEncoder:
    def __init__(self, client: AsyncOpenAI, *, model: str, dimension: int):
        self._model = model
        self._client = client.with_options(max_retries=0, timeout=10.0)
        self._dimension = dimension

    async def encode(self, text: str) -> list[float]:
        response = await self._client.embeddings.create(
            input=[text], model=self._model, dimensions=self._dimension, encoding_format="float",
        )
        item, = response.data
        vector = item.embedding
        if (len(vector) != self._dimension or not any(vector)
                or not all(math.isfinite(value) for value in vector)):
            raise ValueError("向量响应的维度或数值无效。")
        return vector
