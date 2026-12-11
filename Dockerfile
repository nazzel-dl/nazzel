FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg بيستخدمه yt-dlp عشان يدمج الصورة مع الصوت
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py ./

# المنصة (Render) بتبعت PORT في البيئة، والتطبيق بيقرأه. 7860 احتياطي بس.
ENV PORT=7860
EXPOSE 7860
CMD ["python", "app.py"]
