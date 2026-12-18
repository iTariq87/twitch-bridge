FROM python:3.12-slim
# arm64 image, matching the AIOStreams pattern on the AM6B+.
# Streamlink >= 7.5 filters Twitch embedded ads by default.
RUN pip install --no-cache-dir "streamlink>=7.5" \
 && useradd -r -u 10001 bridge
COPY server.py hls_proxy.py twitch_api.py auth.py updater.py entrypoint.py VERSION /app/
# /app writable by bridge so the self-updater can replace files.
RUN chmod 644 /app/*.py /app/VERSION && chown -R bridge /app
USER bridge
EXPOSE 8099
CMD ["python3", "/app/entrypoint.py"]
