# syntax=docker/dockerfile:1
# One image, three processes: "api" (default), "gate" and "probe".
FROM moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c AS buildkit

FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv
COPY --from=buildkit /usr/bin/buildctl /usr/local/bin/buildctl
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
 && printf '#!/bin/sh\nexec python -m app api\n' > /usr/local/bin/api \
 && printf '#!/bin/sh\nexec python -m app gate\n' > /usr/local/bin/gate \
 && printf '#!/bin/sh\nexec python -m app probe\n' > /usr/local/bin/probe \
 && chmod 755 /usr/local/bin/api /usr/local/bin/gate /usr/local/bin/probe
COPY app/ app/
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --retries=12 CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
CMD ["api"]
