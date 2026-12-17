#!/bin/bash
# Creates the Cloud Monitoring alerts for the pipeline. Run once, by someone who can
# administer the project:
#
#   alerts/install.sh someone@example.com
#
# To change them later, edit them in the Cloud Monitoring console or delete them there
# and run this again.
set -euo pipefail
cd "$(dirname "$0")"
PROJECT=sps-by-the-numbers
EMAIL=${1:?usage: install.sh EMAIL}

# Counts the reports that functions/src/pipeline_report.ts logs.
gcloud logging metrics create pipeline_reports --project $PROJECT \
  --description "Runs reported by the transcription pipeline" \
  --log-filter 'resource.type="cloud_run_revision" AND resource.labels.service_name="pipeline-report" AND jsonPayload.pipeline_report.worker:*'

channel=$(gcloud beta monitoring channels create --project $PROJECT --type email \
  --display-name "Transcription pipeline alerts" --channel-labels "email_address=$EMAIL" \
  --format 'value(name)')

for policy in failed-run.json no-runs.json; do
  gcloud monitoring policies create --project $PROJECT \
    --policy-from-file $policy --notification-channels "$channel"
done
