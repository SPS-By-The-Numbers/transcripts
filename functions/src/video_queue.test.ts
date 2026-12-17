import * as Constants from 'config/constants';
import * as TestingUtils from './utils/testing';
import { getCategoryPrivateDb, getCategoryPublicDb } from './utils/firebase';

const CATEGORY = Constants.ALL_CATEGORIES[0];
const AUTH = { user_id: TestingUtils.FAKE_USER_ID, auth_code: TestingUtils.FAKE_AUTH_CODE };
const VIDEO = 'abc_EFG-123';
const OTHER_VIDEO = 'zzz_EFG-123';

function request(method : string, params : object = {}) {
  return TestingUtils.fetchEndpoint('video_queue', method, { ...AUTH, category: CATEGORY, ...params });
}

const patch = (params : object = {}) => request('PATCH', { video_ids: [VIDEO], ...params });
const queue = () => getCategoryPrivateDb(CATEGORY, 'new_vids');
const readEntry = async () => (await queue().child(VIDEO).once('value')).val();

describe('video_queue', () => {
  beforeAll(TestingUtils.beforeAll);

  beforeEach(async () => {
    await queue().remove();
    await getCategoryPublicDb(CATEGORY, 'metadata').remove();
  });

  it('enqueues only videos that are not transcribed or queued', async () => {
    await getCategoryPublicDb(CATEGORY, 'metadata', OTHER_VIDEO).set({ title: 'done' });
    const first = await request('POST', { video_ids: [VIDEO, OTHER_VIDEO] });
    expect(first.status).toEqual(200);
    expect((await first.json()).data).toEqual([VIDEO]);

    const second = await request('POST', { video_ids: [VIDEO, OTHER_VIDEO] });
    expect((await second.json()).data).toEqual([]);
  });

  it('enqueueing requires auth', async () => {
    const response = await request('POST', { video_ids: [VIDEO], auth_code: 'wrong' });
    expect(response.status).toEqual(401);
    expect(await readEntry()).toBeNull();
  });

  it('enqueueing again keeps the failure history', async () => {
    await request('POST', { video_ids: [VIDEO] });
    await patch();
    await patch({ action: 'fail', error: 'gone', permanent: true });
    await request('POST', { video_ids: [VIDEO] });
    expect(await readEntry()).toMatchObject({ attempts: 1, last_error: 'gone' });
    expect((await patch()).status).toEqual(403);
  });

  it('PATCH without an action leases, as the original worker expects', async () => {
    await request('POST', { video_ids: [VIDEO] });
    const response = await patch();
    expect(response.status).toEqual(200);
    expect((await response.json()).data.updated_ids).toEqual([VIDEO]);
    expect(await readEntry()).toMatchObject({ vast_instance: TestingUtils.FAKE_USER_ID });
  });

  it('release clears the lease', async () => {
    await request('POST', { video_ids: [VIDEO] });
    await patch({ lease_minutes: 300 });
    expect((await patch({ action: 'release' })).status).toEqual(200);
    expect(await readEntry()).toMatchObject({ vast_instance: '', lease_expires: '' });
  });

  it('refuses a lease held by someone else', async () => {
    await queue().child(VIDEO).set(
      { add: '2026-01-01', vast_instance: 'other', lease_expires: '2999-01-01T00:00:00.000Z' });
    expect((await patch()).status).toEqual(403);
  });

  it('rejects unknown videos and malformed requests', async () => {
    expect((await patch()).status).toEqual(404);
    expect((await patch({ action: 'explode' })).status).toEqual(400);
    expect((await patch({ video_ids: [] })).status).toEqual(400);
  });

  it('lists and deletes entries', async () => {
    await request('POST', { video_ids: [VIDEO] });
    const listed = await TestingUtils.fetchEndpoint('video_queue', 'GET', AUTH);
    expect(Object.keys((await listed.json()).data[CATEGORY])).toEqual([VIDEO]);
    expect((await request('DELETE', { video_ids: [VIDEO] })).status).toEqual(200);
    expect(await readEntry()).toBeNull();
  });
});
