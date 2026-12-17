# Transcription pipeline

Finds new meeting videos, transcribes them, and publishes the results. It runs on a
server at home because YouTube often refuses downloads from datacenters. Only WhisperX
runs elsewhere, on a vast.ai GPU that is rented when there is audio waiting.

    sps-transcribe.timer          every 6 hours
      sps-ytdlp-update.service    upgrade yt-dlp
      sps-fetch.service           find videos, queue them, download audio
      sps-transcribe.service      rent a GPU, transcribe, publish, destroy the GPU

The queue is in Firebase (`functions/src/utils/queue.ts` describes its states). Files in
`/var/lib/sps-transcribe/work` show how far each video got, so an interrupted run
continues where it stopped.

| Problem | What happens |
| --- | --- |
| Video removed | Parked at once |
| Download or WhisperX fails | Retried after 1, 4, 16 and 24 hours, then parked |
| Live, upcoming or private | Checked again every run |
| YouTube blocks us | The run stops, and no video is blamed |
| GPU machine dies | The current video counts a failure, the others do not |
| This server dies mid-run | The GPU machine destroys itself when its time is up |

Parked videos stay in the queue so that they are not found again. Adding one on the
website's add-video page makes it available again.

## Install or update

    rsync -a --delete tools/transcribe_pipeline/ SERVER:sps-transcribe-src/
    ssh SERVER sudo bash sps-transcribe-src/deploy/install.sh
    ssh SERVER sudo systemctl enable --now sps-transcribe.timer

Secrets are files in `/etc/sps-transcribe/credentials`:

| File | Contents |
| --- | --- |
| `api_auth_code` | Matches `transcripts/private/_admin/vast/orangepi/password` in the database |
| `vast_api_key` | |
| `hf_token` | Optional. The models are in the image. |

`/etc/sps-transcribe/env` can set `SPS_ONLY` (video IDs separated by commas),
`SPS_MAX_VIDEOS`, `SPS_MAX_DPH` (dollars per hour) and `SPS_IMAGE`.

The services run as `sps-transcribe`, which has no login or sudo, and
`deploy/sps-.service.d/sandbox.conf` keeps them off the home network. The vast.ai key is
only given to `sps-transcribe.service`, not to the one that handles downloaded files.

## Alerts

Every run ends by reporting its problems to the `pipeline_report` function. Two Cloud
Monitoring alerts, created by `alerts/install.sh`, send email: one when a run reports
problems, and one when no run has reported for 18 hours, which covers this server
being off, offline or stuck.

## Look at it

    systemctl list-timers sps-transcribe.timer
    journalctl -u sps-fetch -u sps-transcribe --since today
    sudo systemctl start sps-transcribe              # run now
    sudo ls /var/lib/sps-transcribe/logs/VIDEO_ID    # WhisperX output, memory and GPU use

## Test

    python -m unittest

## GPU image

Pushing a change to `gpu/` on main builds the image in Cloud Build. Give it a new tag
in `gpu/cloudbuild.yaml` and `sps_transcribe/config.py` when changing it, wait for the
build, then update the server.
