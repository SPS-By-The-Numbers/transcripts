// State transitions for entries in the `new_vids` work queue.
//
// An entry is in one of these states:
//   available  no lease, and `not_before` has passed
//   leased     `lease_expires` is in the future; only `vast_instance` may act on it
//   backoff    failed recently; `not_before` is in the future
//   parked     `parked` is set. Nothing retries it until it is explicitly requeued.
//
// Parked entries stay in the queue on purpose. They are what stops discovery
// from adding a permanently broken video again on every run.

import { getCategoryPrivateDb } from "./firebase";

import type { CategoryId, VideoId } from "common/params";

export type QueueEntry = {
  add : string;
  lease_expires : string;
  // Holder of the lease. Named for the vast.ai instances that used to be the only workers.
  vast_instance : string;
  attempts? : number;
  not_before? : string;
  last_error? : string;
  parked? : string;
};

export type TransitionResult = { entry : QueueEntry } | { status : number, message : string };
type Transition = (entry : QueueEntry) => TransitionResult;

export const MAX_ATTEMPTS = 5;
export const DEFAULT_LEASE_MINUTES = 40;
export const MAX_LEASE_MINUTES = 12 * 60;
const MAX_ERROR_LENGTH = 1000;
const BASE_BACKOFF_MINUTES = 60;
const MAX_BACKOFF_MINUTES = 24 * 60;

function minutesAfter(now : Date, minutes : number) : string {
  return new Date(now.getTime() + minutes * 60 * 1000).toISOString();
}

export function newEntry(now : Date) : QueueEntry {
  return { add: now.toISOString(), lease_expires: "", vast_instance: "" };
}

export function lease(worker : string, now : Date, minutes : number = DEFAULT_LEASE_MINUTES) : Transition {
  return (entry) => {
    const nowString = now.toISOString();
    if (entry.parked) {
      return { status: 403, message: `parked: ${entry.last_error ?? ""}` };
    }
    if (entry.not_before && entry.not_before > nowString) {
      return { status: 403, message: `backing off until ${entry.not_before}` };
    }
    // The holder can always renew. This lets a worker that crashed pick up where it left off.
    if (entry.lease_expires > nowString && entry.vast_instance !== worker) {
      return { status: 403, message: `leased until ${entry.lease_expires}` };
    }
    return { entry: { ...entry, vast_instance: worker, lease_expires: minutesAfter(now, minutes) } };
  };
}

// Gives the video back without blaming it. For when the worker, not the video, had the problem.
export function release(worker : string) : Transition {
  return (entry) => {
    if (entry.vast_instance !== worker) {
      return { status: 403, message: "not the lease holder" };
    }
    return { entry: { ...entry, vast_instance: "", lease_expires: "" } };
  };
}

// Records a failed attempt. Retries back off, then stop once the entry is parked.
export function fail(worker : string, now : Date, error : string, permanent : boolean) : Transition {
  return (entry) => {
    if (entry.vast_instance !== worker) {
      return { status: 403, message: "not the lease holder" };
    }
    const attempts = (entry.attempts ?? 0) + 1;
    const updated : QueueEntry = {
      ...entry,
      vast_instance: "",
      lease_expires: "",
      attempts,
      last_error: error.slice(0, MAX_ERROR_LENGTH),
    };
    if (permanent || attempts >= MAX_ATTEMPTS) {
      updated.parked = now.toISOString();
    } else {
      updated.not_before = minutesAfter(
        now, Math.min(BASE_BACKOFF_MINUTES * 4 ** (attempts - 1), MAX_BACKOFF_MINUTES));
    }
    return { entry: updated };
  };
}

export async function applyTransition(
    category : CategoryId, videoId : VideoId, transition : Transition) : Promise<TransitionResult> {
  let result : TransitionResult = { status: 404, message: "not in queue" };
  await getCategoryPrivateDb(category, "new_vids", videoId).transaction((entry : QueueEntry | null) => {
    // The first call often sees null because nothing is cached locally. Returning
    // null makes the server compare, and retry with the real value if there is one.
    if (entry === null) {
      result = { status: 404, message: "not in queue" };
      return null;
    }
    result = transition(entry);
    // Returning undefined aborts the transaction and leaves the entry alone.
    return "entry" in result ? result.entry : undefined;
  });
  return result;
}

// Adds a video unless it is already queued. Returns true if it was added.
export async function enqueueIfAbsent(category : CategoryId, videoId : VideoId, now : Date) : Promise<boolean> {
  const { committed } = await getCategoryPrivateDb(category, "new_vids", videoId)
    .transaction((entry : QueueEntry | null) => entry === null ? newEntry(now) : undefined);
  return committed;
}

// Adds a video, or makes an existing entry available again. For explicit human requests.
export async function requeue(category : CategoryId, videoId : VideoId, now : Date) : Promise<void> {
  await getCategoryPrivateDb(category, "new_vids", videoId)
    .transaction((entry : QueueEntry | null) => {
      const leased = entry && entry.lease_expires > now.toISOString();
      return leased ? undefined : newEntry(now);
    });
}
