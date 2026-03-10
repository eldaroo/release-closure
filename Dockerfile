FROM python:3.12-slim

# Install git (needed by GitPython for commits)
RUN apt-get update && apt-get install -y git && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies first (layer cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY src/ ./src/

# Data directory (will be mounted as a Nomad volume)
RUN mkdir -p /data/rca

# Configure git identity (agent will override per-commit)
RUN git config --global user.email "rca-bot@example.com" && \
    git config --global user.name "Release Closure Agent" && \
    git config --global --add safe.directory '*'

EXPOSE 8080

CMD ["python", "-m", "src.main"]
