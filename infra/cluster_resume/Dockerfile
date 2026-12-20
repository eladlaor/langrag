# Morning resume of the paused Atlas cluster, run as the Cloud Run Job
# `langrag-cluster-resume`. Talks to the Atlas Admin API with curl + jq only.
FROM debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl jq \
    && rm -rf /var/lib/apt/lists/*

COPY resume_cluster.sh /usr/local/bin/resume_cluster.sh
RUN chmod +x /usr/local/bin/resume_cluster.sh

USER nobody
ENTRYPOINT ["/usr/local/bin/resume_cluster.sh"]
