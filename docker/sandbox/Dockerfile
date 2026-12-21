# Image for the LOCAL Docker sandbox driver (development only, with your own test repos).
# Production sandboxes run on E2B. Keep this minimal: git for cloning, Node for builds.
FROM node:22-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates tar \
 && rm -rf /var/lib/apt/lists/* \
 && corepack enable \
 && mkdir /workspace \
 && chown node:node /workspace

USER node
WORKDIR /workspace
ENV GIT_TERMINAL_PROMPT=0 CI=true
CMD ["sleep", "infinity"]
