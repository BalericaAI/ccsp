#!/bin/bash
# OpenVAS scan VM bootstrap. Every scan gets a fresh VM; this script runs the
# scan end to end and then deletes the VM.
#
# Inputs (instance metadata): openvas-bucket, openvas-registry, openvas-keep-on-failure
# Inputs (GCS): config/compose.yaml, config/defaults.env, requests/<vm-name>.env (optional)
#
# Talks to GCS and Compute with curl + the metadata-server token, so it doesn't
# depend on the gcloud CLI being on PATH.
set -euo pipefail

MD=http://metadata.google.internal/computeMetadata/v1
md()    { curl -fsS -H 'Metadata-Flavor: Google' "$MD/$1"; }
attr()  { md "instance/attributes/$1" 2>/dev/null || true; }
token() { md instance/service-accounts/default/token | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'; }
enc()   { python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }

NAME=$(md instance/name)
ZONE=$(md instance/zone); ZONE=${ZONE##*/}
PROJECT=$(md project/project-id)
BUCKET=$(attr openvas-bucket)
REGISTRY=$(attr openvas-registry)
KEEP_ON_FAILURE=$(attr openvas-keep-on-failure)
WORK=/opt/openvas
GCS=https://storage.googleapis.com

gcs_get() { curl -fsS -o "$2" -H "Authorization: Bearer $(token)" "$GCS/storage/v1/b/$BUCKET/o/$(enc "$1")?alt=media"; }
gcs_put() { curl -fsS -X POST -H "Authorization: Bearer $(token)" -H "Content-Type: $3" --data-binary "@$1" \
              "$GCS/upload/storage/v1/b/$BUCKET/o?uploadType=media&name=$(enc "$2")" >/dev/null; }
gcs_del() { curl -fsS -X DELETE -H "Authorization: Bearer $(token)" "$GCS/storage/v1/b/$BUCKET/o/$(enc "$1")" >/dev/null 2>&1 || true; }

RC=1
finish() {
  set +e
  echo "openvas-scan: runner exit code $RC"
  if [ -f "$WORK/compose.yaml" ]; then
    (cd "$WORK" && docker compose logs --no-color --tail 300 runner) > "$WORK/runner-tail.log" 2>&1
    gcs_put "$WORK/runner-tail.log" "status/$NAME.runner.log" text/plain
  fi
  gcs_del "requests/$NAME.env"
  gcs_del "requests/$NAME.stop"
  if [ "$RC" != "0" ] && [ "$RC" != "2" ] && [ "$KEEP_ON_FAILURE" = "true" ]; then
    echo "openvas-scan: keeping VM for debugging (max run duration still applies)"
    return
  fi
  echo "openvas-scan: deleting $NAME"
  curl -fsS -X DELETE -H "Authorization: Bearer $(token)" \
    "https://compute.googleapis.com/compute/v1/projects/$PROJECT/zones/$ZONE/instances/$NAME" >/dev/null
}
trap finish EXIT

mkdir -p "$WORK" && cd "$WORK"
# Startup scripts re-run after a reboot; a rebooted scan host can't resume.
if [ -f .started ]; then echo "openvas-scan: VM rebooted mid-scan, giving up"; exit 1; fi
touch .started

echo "openvas-scan: installing Docker"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq docker.io docker-compose-v2 >/dev/null
# Container logs -> Cloud Logging (log name gcplogs-docker-driver)
cat > /etc/docker/daemon.json <<'JSON'
{"log-driver": "gcplogs", "log-opts": {"gcp-log-cmd": "false"}}
JSON
systemctl restart docker

token | docker login -u oauth2accesstoken --password-stdin "https://$REGISTRY"

gcs_get config/compose.yaml compose.yaml
gcs_get config/defaults.env defaults.env
gcs_get "requests/$NAME.env" request.env || : > request.env
cat > instance.env <<ENV
SCAN_ID=$NAME
REPORT_URL=gs://$BUCKET/reports
STATUS_URL=gs://$BUCKET/status/$NAME.json
STOP_URL=gs://$BUCKET/requests/$NAME.stop
ENV

echo "openvas-scan: starting stack (feed containers copy data first)"
docker compose up -d --quiet-pull
RC=$(docker wait "$(docker compose ps -aq runner)")
