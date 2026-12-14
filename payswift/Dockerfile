FROM python:3.12-slim
WORKDIR /app
COPY server.py .
ENV PORT=8081 BIND_HOST=0.0.0.0 PAYSWIFT_SANDBOX_DB=/var/lib/payswift/ledger.sqlite
EXPOSE 8081
CMD ["python", "-u", "server.py"]
