# syntax=docker/dockerfile:1
# quantdesk-core image: the library installed from its wheel, with the contracts bundle, and nothing else.
# It runs `python -m quantdesk_core` (the contracts-vs-lock check). Services build FROM their own images and
# install the pinned wheel; this image exists so the scan, the SBOM and the no-test-doubles check run on what ships.

FROM python:3.12-slim AS build
WORKDIR /src
COPY requirements-build.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements-build.txt
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY contracts ./contracts
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation -w /wheels .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
COPY requirements.txt /tmp/requirements.txt
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
 && pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
 && rm -rf /tmp/wheels /tmp/requirements.txt \
 && pip uninstall -y pip \
 && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin qd
USER 10001:10001
HEALTHCHECK --interval=60s --timeout=10s --start-period=5s --retries=3 CMD ["python", "-I", "-m", "quantdesk_core"]
CMD ["python", "-I", "-m", "quantdesk_core"]
