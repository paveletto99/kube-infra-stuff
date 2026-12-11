FROM python:3.13-slim

RUN pip install --no-cache-dir PyYAML

WORKDIR /app

COPY bin/kubectl-ate /usr/local/bin/kubectl-ate
RUN chmod +x /usr/local/bin/kubectl-ate

COPY orchestrator/ /app/orchestrator/
COPY repos/bot-profiles/registry/bots.yaml /app/registry/bots.yaml
COPY opencode-actor/egress-policy.yaml /app/egress/egress-policy.yaml
COPY opencode-actor/egress-policy-advisor.yaml /app/egress/egress-policy-advisor.yaml

ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PORT=8080

EXPOSE 8080
CMD ["python3", "-m", "orchestrator.app"]
