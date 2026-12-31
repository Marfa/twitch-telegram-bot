# syntax=docker/dockerfile:1
# TinyASR C API is a staticlib; wrap it as libtinyasr.so for ctypes.
FROM rust:1.101-bookworm AS tinyasr
ARG TINYASR_REV=c2e03f26442ab2e4b9e14c3919a85eede2f86d84
RUN apt-get update \
 && apt-get install -y --no-install-recommends git build-essential \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git clone https://github.com/dkaraush/tinyasr.git \
 && cd tinyasr \
 && git checkout "$TINYASR_REV" \
 && cargo build --release --features c-api
RUN cc -shared -fPIC -o /libtinyasr.so \
    -Wl,--whole-archive /src/tinyasr/target/release/libtinyasr.a \
    -Wl,--no-whole-archive -lpthread -ldl -lm

FROM python:3.13-slim
ARG GIGAAM_REV=323ca6982c2238f9a7dd728e769dce09e1bcb908
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg gzip ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=tinyasr /libtinyasr.so /usr/local/lib/libtinyasr.so
RUN ldconfig
WORKDIR /app
# CPU wheels only — default PyPI torch is the CUDA build.
RUN pip install --no-cache-dir torch==2.16.0 torchaudio==2.11.1 \
      --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir \
      "gigaam @ https://github.com/salute-developers/GigaAM/archive/${GIGAAM_REV}.tar.gz"
COPY tinylid.py server.py ./
RUN mkdir -p /models
ENV PYTHONUNBUFFERED=1
ENV ASR_MODEL_DIR=/models
ENV TINYLID_LIB=/usr/local/lib/libtinyasr.so
ENV ASR_PORT=8090
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=5 \
  CMD python -c "import urllib.request; b=urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=4).read(); assert b==b'ok'" || exit 1
CMD ["python", "server.py"]
