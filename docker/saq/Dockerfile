FROM ghcr.io/astral-sh/uv:python3.13-alpine

RUN apk update
RUN apk add bash postgresql-client gcc git

WORKDIR /code

## Program install steps
COPY ./pyproject.toml /code/pyproject.toml
COPY ./uv.lock /code/uv.lock

RUN uv sync --no-default-groups --no-dev --compile-bytecode

COPY . /code

RUN chmod +x /code/docker/saq/entrypoint.sh
ENV SERVICE_ROLE=saq
ENTRYPOINT ["/code/docker/saq/entrypoint.sh"]
