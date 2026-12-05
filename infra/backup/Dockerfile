# Nightly mongodump of the langrag database to GCS, run as the Cloud Run Job
# `langrag-mongo-backup`. Upload goes through the GCS JSON API with the job's
# metadata-server token, so the image needs only mongodump + curl (no gcloud SDK).
FROM debian:12-slim

ARG MONGO_TOOLS_VERSION=100.20.1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSL -o /tmp/tools.deb \
       "https://fastdl.mongodb.org/tools/db/mongodb-database-tools-debian12-x86_64-${MONGO_TOOLS_VERSION}.deb" \
    && apt-get install -y --no-install-recommends /tmp/tools.deb \
    && rm -rf /tmp/tools.deb /var/lib/apt/lists/*

COPY mongo_backup.sh /usr/local/bin/mongo_backup.sh
RUN chmod +x /usr/local/bin/mongo_backup.sh

USER nobody
ENTRYPOINT ["/usr/local/bin/mongo_backup.sh"]
