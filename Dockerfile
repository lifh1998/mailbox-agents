FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 UV_HTTP_TIMEOUT=120
ARG PACKAGE_INDEX=https://pypi.org/simple
ARG WITH_SANDBOX=1
COPY requirements.txt requirements-sandbox.txt ./
RUN python -m pip install --no-cache-dir --index-url "$PACKAGE_INDEX" uv==0.14.0
RUN uv pip install --system --no-cache --index-url "$PACKAGE_INDEX" -r requirements.txt
RUN if [ "$WITH_SANDBOX" = 1 ]; then uv pip install --system --no-cache --require-hashes --index-url "$PACKAGE_INDEX" -r requirements-sandbox.txt; fi \
    && python -m pip check
ARG WITH_MILVUS=off
COPY requirements-milvus.txt ./
RUN case "$(echo "$WITH_MILVUS" | tr '[:upper:]' '[:lower:]')" in \
      1|true|on) uv pip install --system --no-cache --index-url "$PACKAGE_INDEX" -r requirements-milvus.txt && python -m pip check ;; \
      0|false|off) ;; \
      *) echo "Invalid TEAM_MEMORY_MILVUS" >&2; exit 2 ;; \
    esac
COPY core/ core/
COPY bootstrap/ bootstrap/
COPY service/ service/
COPY api/ api/
COPY shipyard/ shipyard/
COPY tests/ tests/
COPY web/ web/
COPY main.py config.py ./
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
