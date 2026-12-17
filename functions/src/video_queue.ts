import * as Constants from 'config/constants';
import { getCategoryPublicDb, getCategoryPrivateDb, getPubSubClient, jsonOnRequest, getUser } from "./utils/firebase";

import { getVideosForCategory } from "./youtube.js";
import { makeResponseJson } from "./utils/response";
import { validateObj } from './utils/validation';
import { checkAuthCode } from './utils/auth';
import { applyTransition, enqueueIfAbsent, fail, lease, release, requeue } from './utils/queue';

import type { UserRecord } from "./utils/firebase";

async function getVideoQueue(req, res) {
  const authError = await checkAuthCode(req.query);
  if (authError) {
    return res.status(401).send(makeResponseJson(false, authError));
  }

  const new_vids = {};
  for (const category of Constants.ALL_CATEGORIES) {
    const category_vids = (await getCategoryPrivateDb(category).child("new_vids").once("value")).val();
    if (category_vids) {
      new_vids[category] = category_vids;
    } else {
      new_vids[category] = [];
    }
  }

  return res.status(200).send(makeResponseJson(true, "New vids", new_vids));
}

// Adds the videos that are neither transcribed nor already queued. Returns the ones added.
async function enqueueNewVideos(category : string, videoIds : string[]) : Promise<string[]> {
  const metadata = await getCategoryPublicDb(category, "metadata").once("value");
  const queue = await getCategoryPrivateDb(category, "new_vids").once("value");
  const candidates = videoIds.filter(id => !metadata.hasChild(id) && !queue.hasChild(id));

  const now = new Date();
  const added = await Promise.all(candidates.map(id => enqueueIfAbsent(category, id, now)));
  return candidates.filter((_, i) => added[i]);
}

async function enqueueVideos(req, res) {
  const authError = await checkAuthCode(req.body);
  if (authError) {
    return res.status(401).send(makeResponseJson(false, authError));
  }

  const requestErrors = validateObj(req.body, 'enqueueVideosRequest');
  if (requestErrors.length) {
    return res.status(400).send(makeResponseJson(false, requestErrors.join(', ')));
  }

  const added = await enqueueNewVideos(req.body.category, req.body.video_ids);
  return res.status(200).send(makeResponseJson(true, "vids enqueued", added));
}

// Scrapes YouTube from here and wakes the cloud transcription jobs.
//
// Deprecated: only the new-video-scrape Cloud Scheduler job uses this, which is
// why it has no auth. Delete it along with that job.
async function findNewVideos(req, res) {
  const added = new Array<string>;
  let hasQueuedVideos = false;

  for (const category of Constants.ALL_CATEGORIES) {
    console.log(`Scraping ${category}`);
    try {
      const category_added = await enqueueNewVideos(category, await getVideosForCategory(category));
      console.log(`${category} adding ${category_added}`);
      added.push(...category_added);
    } catch (e) {
      console.error(`Failed youtube scrape for ${category} ${e}`);
    }

    hasQueuedVideos ||= (await getCategoryPrivateDb(category, "new_vids").once("value")).exists();
  }

  if (hasQueuedVideos) {
    await getPubSubClient().topic("start_transcribe").publishMessage({data: Buffer.from("boo!")});
  }

  return res.status(200).send(makeResponseJson(true, "vids enqueued", added));
}

async function removeItem(req, res) {
  const authError = await checkAuthCode(req.body);
  if (authError) {
    return res.status(401).send(makeResponseJson(false, authError));
  }

  // TODO: validate video_ids.
  const requestErrors = validateObj(req.body, 'reqCategory');
  if (requestErrors.length) {
    return res.status(400).send(makeResponseJson(false, requestErrors.join(', ')));
  }

  const removes = new Array<Promise<void>>;
  for (const vid of req.body.video_ids) {
    removes.push(getCategoryPrivateDb(req.body.category).child("new_vids").child(vid).remove());
  }

  await Promise.all(removes);

  return res.status(200).send(makeResponseJson(true, "Items removed"));
}

async function removeVastInstance(req, res) {
  const authError = await checkAuthCode(req.body);
  if (authError) {
    return res.status(401).send(makeResponseJson(false, authError));
  }

  const vast_ref = getCategoryPrivateDb("_admin").child("vast").child(req.body.user_id);
  await vast_ref.remove();

  await getPubSubClient().topic("stop_transcribe_instance").publishMessage(
    {data: JSON.stringify({instance_ids: [req.body.user_id], remove_stale: true})});

  return res.status(200).send(makeResponseJson(true, "Instance removed"));
}

async function addNewVideo(req, res) {
  const requestErrors = validateObj(req.body, 'reqCategory', 'reqVideoId');
  if (requestErrors.length) {
    return res.status(400).send(makeResponseJson(false, requestErrors.join(', ')));
  }
  const category = req.body.category;

  let user : UserRecord;
  try {
    user = await getUser(req.body?.auth);
  } catch (error) {
    return res.status(401).send(makeResponseJson(false, "Did you forget to login?"));
  }

  const txnId = `${(new Date).toISOString().split(".")[0]}Z`;
  const auditRef = getCategoryPrivateDb(category).child(`audit/${txnId}`);
  console.error("User ", user);
  auditRef.set({
    name: "video POST",
    headers: req.headers,
    body: req.body,
    email: user.email || "",
    emailVerified: user.emailVerified || false,
    uid: user.uid || "",
  });

  await requeue(category, req.body.video_id, new Date());
  await getPubSubClient().topic("start_transcribe").publishMessage({data: Buffer.from("boo!")});
  return res.status(200).send(makeResponseJson(true, `added ${req.body.video_id}`));
}

async function updateEntry(req, res) {
  const authError = await checkAuthCode(req.body);
  if (authError) {
    return res.status(401).send(makeResponseJson(false, authError));
  }

  const requestErrors = validateObj(req.body, 'updateQueueRequest');
  if (requestErrors.length) {
    return res.status(400).send(makeResponseJson(false, requestErrors.join(', ')));
  }

  const { user_id, category, video_ids: [video_id], action, lease_minutes, error, permanent } = req.body;
  const now = new Date();
  let transition;
  if (action === "release") {
    transition = release(user_id);
  } else if (action === "fail") {
    transition = fail(user_id, now, error ?? "unknown error", permanent ?? false);
  } else {
    transition = lease(user_id, now, lease_minutes);
  }

  const result = await applyTransition(category, video_id, transition);
  if ("status" in result) {
    return res.status(result.status).send(makeResponseJson(false, `${video_id} ${result.message}`));
  }

  return res.status(200).send(
    makeResponseJson(true, "Items updated", {updated_ids: [video_id], entry: result.entry}));
}

const video_queue = jsonOnRequest(
  {cors: true, region: [Constants.GCP_REGION], memory: "512MiB"},
  async (req, res) => {
    if (req.method === "GET") {
      return getVideoQueue(req, res);
    } else if (req.method === "PUT") {
      return addNewVideo(req, res);
    } else if (req.method === "POST") {
      // The old scheduler job sends no video_ids.
      return req.body?.video_ids ? enqueueVideos(req, res) : findNewVideos(req, res);
    } else if (req.method === "PATCH") {
      return updateEntry(req, res);
    } else if (req.method === "DELETE") {
      return removeItem(req, res);
    }

    return res.status(405).send(makeResponseJson(false, "Method Not Allowed"));
  }
);

const vast = jsonOnRequest(
  {cors: true, region: [Constants.GCP_REGION]},
  async (req, res) => {
    if (req.method === "DELETE") {
      return removeVastInstance(req, res);
    }

    return res.status(405).send(makeResponseJson(false, "Method Not Allowed"));
  }
);


export {video_queue, vast};
