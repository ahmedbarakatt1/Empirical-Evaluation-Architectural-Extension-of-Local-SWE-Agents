FROM sw403-litellm:1.108.3
USER 65532:65532
WORKDIR /opt/sw403/intervention
COPY repair.py proxy.py ./
ENTRYPOINT ["python", "-m", "uvicorn", "proxy:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
