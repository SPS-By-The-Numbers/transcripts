// Utilities for talking to firebase services.

import { PubSub } from "@google-cloud/pubsub";
import { initializeApp } from "firebase-admin/app";
import { getDatabase } from "firebase-admin/database";
import { getAuth } from "firebase-admin/auth";
import { onRequest } from "firebase-functions/v2/https";

import { makeResponseJson } from "./response";
import { makePublicPath, makePrivatePath } from "common/paths";

import type { AppOptions } from "firebase-admin/app";

export { getDatabase } from "firebase-admin/database";
export { UserRecord } from "firebase-admin/auth";

// Request fields that are credentials and must not end up in Cloud Logging.
const SECRET_FIELDS = ['auth', 'auth_code'];

export function redactSecrets(params : any) {
  if (params === null || typeof params !== 'object' || Array.isArray(params)) {
    return params;
  }
  return Object.fromEntries(Object.entries(params).map(
    ([k, v]) => [k, SECRET_FIELDS.includes(k) ? '<redacted>' : v]));
}

function logReqRes(logFunc, header, req, res) {
  logFunc(header, 'Path: ', req.path,
          'Query: ', redactSecrets(req.query),
          'Body: ', redactSecrets(req.body),
          'Response Status: ', res.statusCode);
}

export function jsonOnRequest(options : object, func) {
  return onRequest(options, async (req, res) => {
    try {
      if ((req as any).url === '/robots.txt') {
        return res.status(200).send("User-agent: *\nDisallow: /\n");
      }
      return await func(req, res);
    } catch (e) {
      console.error("Exception: ", e);
      return res.status(500).send(makeResponseJson(false, "Exception"));
    } finally {
      const statusType = Math.trunc(res.statusCode/100);
      if (statusType === 2) {
        logReqRes(console.log, 'Success ', req, res);
      } else if (statusType === 4) {
        logReqRes(console.warn, 'Client error ', req, res);
      } else {
        logReqRes(console.error, 'Internal error ', req, res);
      }
    }
  });
}

export function getCategoryPublicDb(...parts : string[]) {
  return getDatabase().ref(makePublicPath(...parts));
}

export function getCategoryPrivateDb(...parts : string[]) {
  return getDatabase().ref(makePrivatePath(...parts));
}

const pubSubClient = new PubSub();
export function getPubSubClient() {
  return pubSubClient;
}

// Global intialization for process.
export function initializeFirebase(opts : AppOptions | undefined = undefined) {
  initializeApp(opts);
}

export async function getUser(token) {
  const decodedIdToken = await getAuth().verifyIdToken(token);
  console.error("decoded Id Token", decodedIdToken);
  return await getAuth().getUser(decodedIdToken.uid);
}

export async function getAuthCode(user_id) {
  return (await getCategoryPrivateDb("_admin")
    .child("vast").child(user_id).child("password").once("value")).val();
}

export async function setAuthCode(user_id : string, authCode : string) : Promise<void> {
  return (await getCategoryPrivateDb("_admin")
    .child("vast").child(user_id).child("password").set(authCode));
}
