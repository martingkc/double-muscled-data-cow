# Use official Python image
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Install system dependencies for your packages
RUN apt-get update && apt-get install -y \
    ffmpeg \
    libavcodec-dev \
    libavformat-dev \
    libavutil-dev \
    libswscale-dev \
    libswresample-dev \
    libsndfile1 \
    libsndfile1-dev \
    libgl1 \
    curl \
    gcc \
    g++ \
    git \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt 

RUN pip install psycopg2-binary librosa
RUN pip install flask-cors flask_httpauth langgraph-checkpoint-postgres "psycopg[binary,pool]" langchain-mcp-adapters
<<<<<<< HEAD
# Install CPU-only torch stack first so pyannote-audio doesn't pull the CUDA build.
# Pin torch/torchaudio to 2.3.1 CPU — newer CPU wheels lack the FFmpeg-backed
# torchaudio.io.AudioDecoder that pyannote.audio 3.1.x expects.
RUN pip uninstall -y torch torchvision torchaudio
RUN pip install --no-cache-dir \
    "torch==2.3.1" \
    "torchaudio==2.3.1" \
    --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir "pyannote.audio==3.1.1"
RUN pip install --no-cache-dir whisperx
=======
>>>>>>> 680aada54f6f435510fc78ce21ce42f01e909143




COPY . .

# Expose the port your Flask app runs on
EXPOSE 5001

# Run the application
CMD ["python", "-u", "run.py"]