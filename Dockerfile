# The audiobook inspector parses no media bytes itself: it runs `ffprobe` as an
# isolated, resource-bounded child. That probe is built here from a
# checksum-pinned upstream release rather than installed from the distribution,
# for three reasons. Network support is compiled out, so the slice's
# zero-network invariant is a property of the binary rather than of the sandbox
# around it. The enabled set is exactly the two admitted containers and the
# codecs they carry, so a payload outside that envelope is refused as an
# extraction failure instead of being demuxed by a component the library never
# reads -- `ffprobe` sniffs by content, not by extension, and the distribution
# package's `libavfilter` and `libavdevice` closure, which drags in LLVM, Mesa,
# and X11, never exists at all. In
# exchange this project owns the pin: a CVE in FFmpeg is answered by bumping
# `FFMPEG_VERSION` and `FFMPEG_SHA256` here, not by a base-image rebuild.
FROM debian:bookworm-slim@sha256:88200866dfff7ea7f5cbcb6ec7c8a701889efe6fe859fe64d6990e4b07ea4171 AS probe-build
ARG FFMPEG_VERSION=9.0.3
ARG FFMPEG_SHA256=ca9648b3add91f598ae8fecdddc18d8e58adc210efff22fd14a3ed39664aa7da
RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ca-certificates curl gcc libc6-dev make pkg-config xz-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSLO "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
    && echo "${FFMPEG_SHA256}  ffmpeg-${FFMPEG_VERSION}.tar.xz" | sha256sum -c - \
    && tar xf "ffmpeg-${FFMPEG_VERSION}.tar.xz"
WORKDIR /src/ffmpeg-${FFMPEG_VERSION}
# `--disable-x86asm` keeps an assembler out of the build's supply chain: reading
# container headers uses no SIMD decode path, and the flag is a no-op on arm64,
# so both architectures build from the same inputs. There is no PNG decoder: it
# needs zlib, which `--disable-autodetect` leaves out, and reading a cover's
# codec name needs no decoder. The PNG parser needs neither.
RUN ./configure \
        --disable-everything --disable-network --disable-autodetect --disable-doc \
        --disable-avdevice --disable-avfilter --disable-swscale --disable-swresample \
        --disable-encoders --disable-muxers --disable-filters \
        --disable-indevs --disable-outdevs --disable-hwaccels --disable-bsfs \
        --disable-ffmpeg --disable-ffplay \
        --disable-x86asm \
        --enable-ffprobe \
        --enable-demuxer=mov,mp3 \
        --enable-decoder=aac,mp3,mjpeg \
        --enable-parser=aac,mpegaudio,mjpeg,png \
        --enable-protocol=file,pipe,fd \
    && make -j"$(nproc)" ffprobe \
    && strip ffprobe \
    && install -m 0755 ffprobe /usr/local/bin/ffprobe
# The licences this build is distributed under (with the IJG notice its
# libjpeg-derived DCT code carries), and the release it came from, for the
# notices stage below.
RUN install -D -m 0644 COPYING.LGPLv2.1 /licenses/ffmpeg/COPYING.LGPLv2.1 \
    && install -m 0644 LICENSE.md /licenses/ffmpeg/LICENSE.md \
    && sed -n '1,/\*\//p' libavcodec/jrevdct.c > /licenses/ffmpeg/IJG-notice.txt \
    && grep -q "Independent JPEG Group" /licenses/ffmpeg/IJG-notice.txt \
    && printf '{"version": "%s", "url": "https://ffmpeg.org/releases/ffmpeg-%s.tar.xz", "sha256": "%s"}\n' \
        "${FFMPEG_VERSION}" "${FFMPEG_VERSION}" "${FFMPEG_SHA256}" > /licenses/ffmpeg/source.json

FROM node:26.15.0-bookworm-slim@sha256:4a5807762790d6e489c993634938788d597859e636be4c5219f4f3690119ba2f AS frontend-build
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN cd frontend \
    && npm install --global --ignore-scripts --no-audit --no-fund "npm@$(node -p 'require("./package.json").engines.npm')" \
    && npm ci --ignore-scripts --no-audit --no-fund
COPY frontend ./frontend
COPY docs/reference/review-openapi-v1.json ./docs/reference/review-openapi-v1.json
COPY src/mechanical_librarian/interfaces/web/settings_vocabulary.json ./src/mechanical_librarian/interfaces/web/settings_vocabulary.json
RUN cd frontend \
    && test "$(node --version)" = "v$(node -p 'require("./package.json").engines.node')" \
    && test "$(npm --version)" = "$(node -p 'require("./package.json").engines.npm')" \
    && npm run generate \
    && npm run typecheck \
    && npm run build

FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
WORKDIR /build
COPY pyproject.toml setup.py uv.lock README.md LICENSE ./
COPY LICENSES ./LICENSES
COPY scripts/build_frontend.py ./scripts/build_frontend.py
COPY src ./src
COPY --from=frontend-build /build/frontend/dist /frontend-dist
# The container cannot write bytecode: it runs as an unprivileged user on a
# read-only root. Without it in the image every process compiles each module
# it imports from source: the server at each start, the health check every 30
# seconds, and the reader child started for each ebook, audiobook and cover.
# So the application and its dependencies are compiled here and the standard
# library in the final stage (#2324). The bytecode is hash-based and unchecked
# (PEP 552): it holds no file time, so a build that rewrites times cannot make
# it stale, and the same source gives the same bytes. `-f` replaces the
# timestamp bytecode the compiling interpreter wrote for its own imports, and
# `compileall` fails the build if a file does not compile.
RUN ML_FRONTEND_PREBUILT_DIR=/frontend-dist \
    UV_PROJECT_ENVIRONMENT=/opt/mechanical-librarian \
    uv sync --frozen --no-dev --no-editable \
    && /opt/mechanical-librarian/bin/python -m compileall -q -f \
        --invalidation-mode unchecked-hash /opt/mechanical-librarian/lib
# The commit this checkout is on, which Settings shows for a build with no
# release tag (#2910). A context with no `.git` folder, such as an archive or a
# linked worktree, leaves the file empty and the commit unknown.
RUN --mount=type=bind,target=/context \
    : > /source-commit; \
    cd /context/.git 2>/dev/null || exit 0; \
    ref="$(sed -n 's/^ref: //p' HEAD)"; \
    { if [ -z "$ref" ]; then cat HEAD; \
      elif [ -f "$ref" ]; then cat "$ref"; \
      else awk -v ref="$ref" '$2 == ref { print $1 }' packed-refs; fi; } 2>/dev/null \
    | grep -Ex '[0-9a-f]{40}' > /source-commit || :

# Every third-party component the image and its browser interface carry gets
# its licence text here (ADR-0116, decision 7). This stage starts from the
# shipped stage's own base, so the Debian packages and the interpreter it reads
# are the ones that ship. It downloads only what it can check by hash: the
# CPython source release the base image records in `PYTHON_SHA256`, the Rust
# crates pydantic-core's own SBOM lists with their SHA-256, and the reviewed
# Rust toolchain's standard library source. The script stops the build when
# any component has no licence text, or a file in the virtual environment
# belongs to no component.
FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS notices
COPY --from=probe-build /usr/local/bin/ffprobe /usr/local/bin/ffprobe
COPY --from=probe-build /licenses/ffmpeg /notices/ffmpeg
COPY --from=frontend-build /build/frontend/build-notices/browser-packages.json /notices/browser-packages.json
COPY --from=build /opt/mechanical-librarian /opt/mechanical-librarian
COPY LICENSES/Inter-OFL-1.1.txt /notices/Inter-OFL-1.1.txt
COPY scripts/write_third_party_notices.py /notices/write_third_party_notices.py
COPY scripts/third_party_notice_texts /notices/texts
RUN python3 -I /notices/write_third_party_notices.py \
        --output /licenses \
        --virtualenv /opt/mechanical-librarian \
        --site-packages /opt/mechanical-librarian/lib/python3*/site-packages \
        --site-packages "$(python3 -I -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
        --browser-notices /notices/browser-packages.json \
        --font-licence /notices/Inter-OFL-1.1.txt \
        --ffmpeg-dir /notices/ffmpeg \
        --ffprobe /usr/local/bin/ffprobe \
        --supplement-texts /notices/texts \
        --cpython-source-url "https://www.python.org/ftp/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tar.xz" \
        --cpython-sha256 "${PYTHON_SHA256}" \
        --cpython-version "${PYTHON_VERSION}"

FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c
COPY --from=probe-build /usr/local/bin/ffprobe /usr/local/bin/ffprobe
# The base image ships its standard library without bytecode. Its own
# `site-packages` holds only pip, which nothing in the container runs.
RUN /usr/local/bin/ffprobe -version \
    && python -m compileall -q -f --invalidation-mode unchecked-hash \
        -x '/site-packages/' \
        "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
    && groupadd --system --gid 65532 librarian \
    && useradd --system --uid 65532 --gid librarian --home-dir /nonexistent --shell /usr/sbin/nologin librarian \
    && install -d -o librarian -g librarian -m 0700 /data
COPY --from=build /opt/mechanical-librarian /opt/mechanical-librarian
COPY --from=notices /licenses /opt/mechanical-librarian/licenses
COPY --from=build /source-commit /opt/mechanical-librarian/source-commit
USER 65532:65532
# Two glibc malloc arenas instead of one per thread, so the memory the server
# frees can be returned to the kernel rather than held in fragmented arenas.
ENV MALLOC_ARENA_MAX=2
EXPOSE 8443
VOLUME ["/data"]
# The image carries no curl and no wget, and gains neither: the probe is the
# installed interpreter asking the server over loopback. `start-period` covers
# what a start does before the server binds: the first-run store creation and
# the whole-database check, which grows with the library (#2492). The first
# passing probe ends it, so a quick start is healthy at once.
HEALTHCHECK --interval=30s --timeout=10s --start-period=600s --start-interval=5s \
    --retries=3 \
    CMD ["/opt/mechanical-librarian/bin/mechanical-librarian-container-health"]
ENTRYPOINT ["/opt/mechanical-librarian/bin/mechanical-librarian-container"]
