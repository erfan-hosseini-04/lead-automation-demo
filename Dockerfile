FROM python:3.12-slim
WORKDIR /app
COPY app.py index.html ./
RUN useradd --create-home app && mkdir /data && chown app /data
USER app
ENV DB_PATH=/data/leads.db PYTHONUNBUFFERED=1 PORT=8080 HOST=0.0.0.0
EXPOSE 8080
CMD ["python", "app.py"]
