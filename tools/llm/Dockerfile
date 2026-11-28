FROM mcr.microsoft.com/azure-cli:2.91.0
COPY tools/llm/requirements.txt /tmp/requirements.txt
RUN python3 -m ensurepip && python3 -m pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /app
COPY tools/llm /app/tools/llm
CMD ["python3", "-m", "tools.llm.azure_proxy"]
