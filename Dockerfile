# Use Python 3.12 slim image as base
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    curl \
    postgresql-client \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Copy dependency files
COPY pyproject.toml uv.lock ./
COPY requirements.txt ./

# Install UV package manager
RUN pip install --no-cache-dir uv

# Install the CPU-only PyTorch first (9 December 2026). The server has no
# GPU, but a plain install of sentence-transformers pulls the GPU build of
# PyTorch with 15 NVIDIA CUDA packages and Triton: gigabytes of image and
# extra memory for nothing. Installed first, the CPU build already satisfies
# sentence-transformers, so the next step leaves it alone.
RUN uv pip install --system --index-url https://download.pytorch.org/whl/cpu torch==2.15.0

# Install Python dependencies using uv
RUN uv pip install --system -r requirements.txt

# Memory on a shared multi-core machine (Railway bills memory used):
# - MALLOC_ARENA_MAX=2: Python's threads each grow their own memory pool
#   (arena) by default; two shared pools stop that slow growth.
# - OMP/MKL/torch threads at 2: the embedding model encodes one short text
#   at a time; a thread pool per core only holds memory.
# - TOKENIZERS_PARALLELISM=false: no extra tokenizer threads.
ENV MALLOC_ARENA_MAX=2 \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2 \
    TOKENIZERS_PARALLELISM=false

# Copy application code
COPY . .
COPY start.sh ./
RUN chmod +x start.sh

# Create non-root user for security
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

# Expose port
EXPOSE 8000

# Health check endpoint
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
  CMD curl -f http://localhost:${PORT:-8000}/health || exit 1

CMD ["./start.sh"]
