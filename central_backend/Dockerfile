FROM python:3.11-slim
WORKDIR /app
COPY central_backend /app/central_backend
ENV HOST=0.0.0.0 PORT=8780
EXPOSE 8780
CMD ["python", "-m", "central_backend"]
