# Gatehouse -- Local AI Code Review CLI
# Built on Hummingbird Python image (Red Hat UBI-based)
#
# Requires git at runtime (calls git diff / git ls-files), so uses the
# builder variant which includes shell and dnf.
#
# Build:
#   podman build -t quay.io/fatherlinux/gatehouse .
#
# Run (bind-mount your repo):
#   podman run --rm -e OPENROUTER_API_KEY -v $(pwd):/repo:ro,Z -w /repo \
#     quay.io/fatherlinux/gatehouse --base main
#
# Run with specific flags:
#   podman run --rm -e OPENROUTER_API_KEY -v $(pwd):/repo:ro,Z -w /repo \
#     quay.io/fatherlinux/gatehouse --staged --agents bugs,security

FROM quay.io/hummingbird/python:3.14-fips-builder AS lock
USER 0
RUN pip install --no-cache-dir uv==0.13.7
WORKDIR /lock
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project \
      --format requirements-txt -o /requirements.txt

# Hummingbird FIPS builder bug: rpm can't verify ML-DSA-87+Ed448 package signatures
# under the FIPS policy, so dnf runs on the non-FIPS builder (gpgcheck still on) and
# only the files of the packages it adds are copied into the FIPS image. The grep keeps
# the non-FIPS crypto-policy and OpenSSL config out, so the FIPS image keeps its own.
# Revert when fixed.
FROM quay.io/hummingbird/python:3.14-builder AS pkgs
USER 0
RUN rpm -qa | sort > /tmp/before && \
    dnf install -y git-core && dnf clean all && \
    rpm -qa | sort | comm -13 /tmp/before - | \
    grep -Ev '^(crypto-policies|openssl-config|openssl-fips)' > /tmp/added && \
    mkdir /staging && \
    xargs -r rpm -ql < /tmp/added | sort -u | while read -r f; do \
        if [ -d "$f" ] && [ ! -L "$f" ]; then \
            mkdir -p "/staging$f" && chmod --reference="$f" "/staging$f"; \
        elif [ -e "$f" ] || [ -L "$f" ]; then \
            cp -a --parents "$f" /staging/; \
        fi; \
    done

FROM quay.io/hummingbird/python:3.14-fips-builder
USER 0

COPY --from=pkgs /staging/ /
# Fails the build if a staged file or shared library is missing.
RUN git --version

WORKDIR /app
RUN python3 -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"
COPY --from=lock /requirements.txt /tmp/requirements.txt
# pip 26.2 vendors certifi 2026.6.17 (GHSA-6q48-6c7w-9gw2); 26.2.2 is fixed
RUN pip install --no-cache-dir --upgrade "pip>=26.2.2" && \
    pip install --no-cache-dir --no-deps -r /tmp/requirements.txt
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir --no-deps .

LABEL name="gatehouse" \
      version="0.34.0" \
      summary="Local AI code review CLI using concurrent LLM agents" \
      description="5-agent concurrent code review with anti-noise prompting" \
      maintainer="crunchtools.com" \
      url="https://github.com/crunchtools/gatehouse" \
      org.opencontainers.image.source="https://github.com/crunchtools/gatehouse" \
      org.opencontainers.image.description="Local AI code review CLI" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

WORKDIR /repo
ENTRYPOINT ["gatehouse"]
