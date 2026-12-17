import { DEFAULT_LEASE_MINUTES, MAX_ATTEMPTS, fail, lease, newEntry, release } from './queue';

import type { QueueEntry, TransitionResult } from './queue';

const NOW = new Date('2026-12-17T00:00:00Z');
const LATER = new Date('2026-12-17T00:10:00Z');

function entryOf(result : TransitionResult) : QueueEntry {
  if (!("entry" in result)) {
    throw new Error(`rejected: ${result.message}`);
  }
  return result.entry;
}

const leased = () => entryOf(lease('me', NOW)(newEntry(NOW)));

describe('queue transitions', () => {
  it('leases an available entry', () => {
    const entry = leased();
    expect(entry.vast_instance).toEqual('me');
    expect(new Date(entry.lease_expires).getTime() - NOW.getTime())
      .toEqual(DEFAULT_LEASE_MINUTES * 60 * 1000);
  });

  it('refuses another worker until the lease expires', () => {
    expect(lease('other', LATER)(leased())).toMatchObject({ status: 403 });
    const afterExpiry = new Date('2026-12-17T01:00:00Z');
    expect(entryOf(lease('other', afterExpiry)(leased())).vast_instance).toEqual('other');
  });

  it('lets the holder renew', () => {
    expect(entryOf(lease('me', LATER, 120)(leased())).lease_expires).toEqual('2026-12-17T02:10:00.000Z');
  });

  it('release makes the entry available and does not count as an attempt', () => {
    const entry = entryOf(release('me')(leased()));
    expect(entry.attempts).toBeUndefined();
    expect(entryOf(lease('other', LATER)(entry)).vast_instance).toEqual('other');
  });

  it('only the holder can release or fail', () => {
    expect(release('other')(leased())).toMatchObject({ status: 403 });
    expect(fail('other', NOW, 'x', false)(leased())).toMatchObject({ status: 403 });
  });

  it('failure backs off, then parks', () => {
    let entry = leased();
    let now = NOW;
    for (let i = 1; i < MAX_ATTEMPTS; i++) {
      entry = entryOf(fail('me', now, 'boom', false)(entry));
      expect(entry).toMatchObject({ attempts: i, last_error: 'boom' });
      expect(entry.parked).toBeUndefined();
      expect(lease('me', now)(entry)).toMatchObject({ status: 403 });
      now = new Date(entry.not_before!);
      entry = entryOf(lease('me', now)(entry));
    }
    entry = entryOf(fail('me', now, 'boom', false)(entry));
    expect(entry.parked).toBeDefined();
    expect(lease('me', new Date('2030-01-01T00:00:00Z'))(entry)).toMatchObject({ status: 403 });
  });

  it('permanent failure parks at once', () => {
    expect(entryOf(fail('me', NOW, 'private video', true)(leased())).parked).toBeDefined();
  });
});
