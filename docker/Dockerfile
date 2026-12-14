
FROM public.ecr.aws/lambda/python:3.12 AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV UV_HTTP_TIMEOUT=300
ENV UV_HTTP_RETRIES=10

WORKDIR /build

COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --frozen --no-dev --no-emit-project -o requirements.txt \
    && uv pip install \
       --python-platform x86_64-manylinux2014 \
       --python 3.12 \
       --compile-bytecode \
       --no-cache \
       --target "${LAMBDA_TASK_ROOT}" \
       -r requirements.txt

FROM public.ecr.aws/lambda/python:3.12

COPY --from=builder ${LAMBDA_TASK_ROOT} ${LAMBDA_TASK_ROOT}
COPY src/ ${LAMBDA_TASK_ROOT}/src/

CMD ["src.agent.handler.lambda_handler"]
