Missing features:
    * Download selector
    * Storage bucket difference for archives.
    * Help instructions.
    * Text extract.
    * Periodic Meilisearch update.
    * Cloud scheduler into Cloud function onSchedule.

Bugs:
    * Speaker 99 means "unknown speaker" (UnknownSpeakerNum in common/transcript.ts
      and utilities/client/speaker.ts), but diarization also numbers real speakers
      and reaches SPEAKER_99 in meetings with 100 or more of them, such as long
      public hearings (seattle-city-council/5y3AbMpgK6Y has 152). That speaker is
      shown and labeled as unknown. Fix by using a value diarization cannot
      produce, such as -1, and migrating stored transcripts that use 99.
