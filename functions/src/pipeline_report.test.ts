import * as TestingUtils from './utils/testing';

const AUTH = { user_id: TestingUtils.FAKE_USER_ID, auth_code: TestingUtils.FAKE_AUTH_CODE };
const report = (params : object) => TestingUtils.fetchEndpoint('pipeline_report', 'POST', { ...AUTH, ...params });

describe('pipeline_report', () => {
  beforeAll(TestingUtils.beforeAll);

  it('accepts clean and failed runs', async () => {
    expect((await report({ problems: [] })).status).toEqual(200);
    expect((await report({ problems: ['blocked by YouTube'] })).status).toEqual(200);
  });

  it('rejects malformed reports', async () => {
    expect((await report({})).status).toEqual(400);
    expect((await report({ problems: 'everything' })).status).toEqual(400);
  });
});
