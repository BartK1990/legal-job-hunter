FROM python:3.13-slim AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Europe/Warsaw HOME=/tmp
COPY pyproject.toml config.example.yaml ./
COPY jobhunter ./jobhunter
# Editable, so the app looks for config.yaml and data/ in /app, as it does outside Docker.
RUN pip install --no-cache-dir -e . && install -d -o 1000 -g 1000 data
USER 1000:1000
EXPOSE 8000
HEALTHCHECK --start-period=10s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/job/log', timeout=3)"]
CMD ["jobhunter", "serve", "--host", "0.0.0.0", "--no-browser"]

# Optional: the app plus Claude Code, for the AI step on a Claude subscription.
FROM node:22-slim AS claude-download
RUN npm install -g @anthropic-ai/claude-code \
 && cp -L "$(command -v claude)" /claude && /claude --version

FROM base AS claude-code
COPY --from=claude-download /claude /usr/local/bin/claude

# The default image (last stage).
FROM base AS app
