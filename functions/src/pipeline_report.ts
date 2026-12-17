import * as Constants from 'config/constants';
import * as logger from "firebase-functions/logger";
import { jsonOnRequest } from "./utils/firebase";
import { makeResponseJson } from "./utils/response";
import { validateObj } from './utils/validation';
import { checkAuthCode } from './utils/auth';

// The transcription pipeline calls this at the end of every run. The log entry is
// what the Cloud Monitoring alerts in tools/transcribe_pipeline/alerts watch: one
// fires when a run reports problems, the other when the reports stop coming.
const pipeline_report = jsonOnRequest(
  {cors: false, region: [Constants.GCP_REGION]},
  async (req, res) => {
    if (req.method !== "POST") {
      return res.status(405).send(makeResponseJson(false, "Method Not Allowed"));
    }

    const authError = await checkAuthCode(req.body);
    if (authError) {
      return res.status(401).send(makeResponseJson(false, authError));
    }

    const requestErrors = validateObj(req.body, 'pipelineReportRequest');
    if (requestErrors.length) {
      return res.status(400).send(makeResponseJson(false, requestErrors.join(', ')));
    }

    const problems : string[] = req.body.problems;
    logger.write({
      severity: problems.length ? "ERROR" : "INFO",
      message: `transcription pipeline run by ${req.body.user_id}: ` +
               (problems.length ? problems.join("; ") : "ok"),
      pipeline_report: {
        worker: req.body.user_id,
        ok: problems.length === 0,
        problems: problems.join("; ").slice(0, 900),
      },
    });

    return res.status(200).send(makeResponseJson(true, "reported"));
  }
);

export {pipeline_report};
