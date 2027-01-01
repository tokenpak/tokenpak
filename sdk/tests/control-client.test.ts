import { readFileSync } from 'fs';
import http from 'http';
import { AddressInfo } from 'net';
import { join } from 'path';
import {
  DEFAULT_PROXY_URL,
  SessionRerouteError,
  SpendGuardBlockedError,
  TokenPakControlClient,
  TokenPakError,
  parseControlPlaneError,
  parseRerouteHeaders,
  prependTipDirective,
  prependTpkDirective,
  tipDirective,
  tpkDirective,
} from '../src';
import type { TipDirectiveOptions, TpkDirectiveOptions } from '../src';
import * as built from '../dist';

const REASONS: Array<[string, string]> = JSON.parse(
  readFileSync(join(__dirname, '../../tests/fixtures/directive_reasons.json'), 'utf8')
);

describe('TIP Control-Plane TypeScript SDK', () => {
  let server: http.Server;
  let baseUrl: string;
  let lastMethod = '';
  let lastPath = '';
  let lastHeaders: http.IncomingHttpHeaders = {};
  let lastBody: unknown = null;

  beforeAll((done) => {
    server = http.createServer((req, res) => {
      lastMethod = req.method ?? '';
      lastPath = req.url ?? '';
      lastHeaders = req.headers;

      const chunks: Buffer[] = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        const raw = Buffer.concat(chunks).toString('utf-8');
        lastBody = raw ? JSON.parse(raw) : null;

        res.setHeader('Content-Type', 'application/json');

        if (req.url === '/v1/messages/forecast') {
          res.end(
            JSON.stringify({
              model: 'claude-sonnet-4-6',
              cost_usd: { p50: 0.04, p90: 0.09 },
            })
          );
          return;
        }
        if (req.url === '/v1/messages/reroute') {
          if ((lastBody as Record<string, unknown>)?.force_402) {
            res.statusCode = 402;
            res.end(
              JSON.stringify({
                type: 'error',
                error: {
                  type: 'tokenpak_reroute_recommended',
                  message: 'Cold start saves 78%',
                  action: 'reroute',
                  cache_state: 'expired',
                  continue_horizon_usd: 0.45,
                  cold_start_horizon_usd: 0.1,
                  savings_usd: 0.35,
                  savings_pct: 77.8,
                  tokens_shed: 42000,
                  reasons: ['cache_ttl_expired', 'topic_pivot'],
                  handoff_pak_path: '/tmp/reroute.pak.json',
                  seed_prompt: 'Resume auth refactor.',
                },
              })
            );
            return;
          }
          res.end(
            JSON.stringify({
              action: 'continue',
              savings_usd: 0,
            })
          );
          return;
        }
        if (req.url === '/v1/messages/session-economics') {
          res.end(JSON.stringify({ session_id: 'sess-1', spent_usd: 0.12 }));
          return;
        }
        if (req.url?.startsWith('/v1/cache-audit')) {
          res.end(
            JSON.stringify({
              window_hours: 48,
              total_requests: 10,
              hit_rate: 0.8,
            })
          );
          return;
        }
        if (req.url?.startsWith('/v1/paks/handoffs')) {
          res.end(JSON.stringify({ handoffs: [{ pak_id: 'pak_1' }], count: 1 }));
          return;
        }
        if (req.url === '/status') {
          res.end(JSON.stringify({ ok: true }));
          return;
        }
        res.statusCode = 404;
        res.end(JSON.stringify({ error: 'not_found' }));
      });
    });

    server.listen(0, '127.0.0.1', () => {
      const addr = server.address() as AddressInfo;
      baseUrl = `http://127.0.0.1:${addr.port}`;
      done();
    });
  });

  afterAll((done) => {
    server.close(done);
  });

  test('defaults to local proxy port 8766', () => {
    const client = new TokenPakControlClient();
    expect(client.baseUrl).toBe(DEFAULT_PROXY_URL);
    expect(DEFAULT_PROXY_URL).toBe('http://127.0.0.1:8766');
  });

  test('calls forecast, reroute, sessionEconomics, cacheAudit, and handoffs', async () => {
    const client = new TokenPakControlClient({
      baseUrl,
      authToken: 'tok-secret',
      sessionId: 'sess-1',
      agentId: 'coder',
    });

    const fc = await client.forecast({
      model: 'claude-sonnet-4-6',
      messages: [{ role: 'user', content: 'hi' }],
    });
    expect(lastMethod).toBe('POST');
    expect(lastPath).toBe('/v1/messages/forecast');
    expect(lastHeaders.authorization).toBe('Bearer tok-secret');
    expect(lastHeaders['x-tokenpak-session']).toBe('sess-1');
    expect(lastHeaders['x-tokenpak-agent']).toBe('coder');
    expect(fc.model).toBe('claude-sonnet-4-6');

    const rr = await client.reroute({
      model: 'claude-sonnet-4-6',
      messages: [{ role: 'user', content: 'hi' }],
      horizonTurns: 5,
    });
    expect(rr.action).toBe('continue');

    const econ = await client.sessionEconomics();
    expect(econ.session_id).toBe('sess-1');

    const audit = await client.cacheAudit({ hours: 48, model: 'claude' });
    expect(lastPath).toContain('/v1/cache-audit');
    expect(lastPath).toContain('hours=48');
    expect(audit.hit_rate).toBe(0.8);

    const handoffs = await client.handoffs({ limit: 5 });
    expect(lastPath).toContain('/v1/paks/handoffs');
    expect(handoffs.count).toBe(1);
  });

  test('only handoffs() sends TOKENPAK_PROXY_KEY, and a header of the user wins', async () => {
    const before = process.env.TOKENPAK_PROXY_KEY;
    const sent = async (Client: typeof TokenPakControlClient, headers?: Record<string, string>) => {
      const client = new Client({ baseUrl, headers });
      await client.cacheAudit();
      expect(lastHeaders['x-tpk-key']).toBe(headers?.['x-tpk-key']);
      await client.handoffs();
      return lastHeaders['x-tpk-key'];
    };
    try {
      // The source, and the package as others load it.
      for (const Client of [TokenPakControlClient, built.TokenPakControlClient as never]) {
        process.env.TOKENPAK_PROXY_KEY = ' synthetic-key ';
        expect(await sent(Client)).toBe('synthetic-key');
        expect(await sent(Client, { 'x-tpk-key': 'own' })).toBe('own');
        for (const none of ['', '  ', 'a\nb']) {
          process.env.TOKENPAK_PROXY_KEY = none;
          expect(await sent(Client)).toBeUndefined();
        }
      }
    } finally {
      if (before === undefined) delete process.env.TOKENPAK_PROXY_KEY;
      else process.env.TOKENPAK_PROXY_KEY = before;
    }
  });

  test('handoffs() sends the key to no proxy of the environment', async () => {
    const seen: (string | undefined)[] = [];
    const forward = http.createServer((req, res) => {
      seen.push(req.headers['x-tpk-key'] as string | undefined);
      res.end('{"count": 7}');
    });
    await new Promise<void>((done) => forward.listen(0, '127.0.0.1', done));
    const address = `http://127.0.0.1:${(forward.address() as AddressInfo).port}`;
    const before = { ...process.env };
    try {
      for (const name of ['HTTP_PROXY', 'http_proxy']) process.env[name] = address;
      for (const name of ['NO_PROXY', 'no_proxy']) delete process.env[name];
      for (const Client of [TokenPakControlClient, built.TokenPakControlClient as never]) {
        const client = new (Client as typeof TokenPakControlClient)({ baseUrl });
        process.env.TOKENPAK_PROXY_KEY = 'synthetic-key';
        expect((await client.handoffs()).count).toBe(1);
        expect(lastHeaders['x-tpk-key']).toBe('synthetic-key');
        expect(seen).toEqual([]);
        // Without the key, the request goes as before.
        delete process.env.TOKENPAK_PROXY_KEY;
        expect((await client.handoffs()).count).toBe(7);
        expect(seen.splice(0)).toEqual([undefined]);
      }
    } finally {
      process.env = before;
      await new Promise((done) => forward.close(done));
    }
  });

  test('decodes HTTP 402 SessionRerouteError from proxy', async () => {
    const client = new TokenPakControlClient({ baseUrl });
    await expect(
      client.reroute({
        model: 'claude-sonnet-4-6',
        messages: [{ role: 'user', content: 'pivot' }],
        extra: { force_402: true },
      })
    ).rejects.toThrow(SessionRerouteError);

    try {
      await client.reroute({
        model: 'claude-sonnet-4-6',
        messages: [{ role: 'user', content: 'pivot' }],
        extra: { force_402: true },
      });
    } catch (err) {
      expect(err).toBeInstanceOf(SessionRerouteError);
      const r = err as SessionRerouteError;
      expect(r.statusCode).toBe(402);
      expect(r.savingsUsd).toBeCloseTo(0.35);
      expect(r.tokensShed).toBe(42000);
      expect(r.seedPrompt).toBe('Resume auth refactor.');
    }
  });

  test('parseControlPlaneError decodes SpendGuardBlockedError soft & hard stops', () => {
    const soft = parseControlPlaneError(402, {
      error: {
        type: 'tokenpak_spend_guard_blocked',
        message: 'Exceeds per-turn cap',
        reason: 'projected_cost_exceeded',
        projected_cost_usd: 1.42,
        pending_id: 'pend-9',
        retryable: true,
      },
    });
    expect(soft).toBeInstanceOf(SpendGuardBlockedError);
    expect((soft as SpendGuardBlockedError).isHardStop).toBe(false);
    expect((soft as SpendGuardBlockedError).projectedCostUsd).toBeCloseTo(1.42);

    const hard = parseControlPlaneError(402, {
      error: {
        type: 'tokenpak_spend_guard_hard_blocked',
        message: 'Hard stop exceeded',
        reason: 'daily_hard_cap',
        retryable: false,
      },
    });
    expect(hard).toBeInstanceOf(SpendGuardBlockedError);
    expect((hard as SpendGuardBlockedError).isHardStop).toBe(true);

    // An earlier proxy did not send `retryable` for a rolling cap.
    for (const more of [{ retryable: false }, {}]) {
      const cap = parseControlPlaneError(402, {
        error: {
          type: 'tokenpak_spend_guard_rolling_cap_blocked',
          message: 'Rolling cap exceeded',
          cap_dimension: 'per_agent_cost_usd',
          ...more,
        },
      });
      expect(cap).toBeInstanceOf(SpendGuardBlockedError);
      expect((cap as SpendGuardBlockedError).retryable).toBe(false);
      expect((cap as SpendGuardBlockedError).isHardStop).toBe(true);
    }
  });

  test.each([
    ['tokenpak_guard_cancel_incomplete', 402, false],
    ['tokenpak_guard_evaluator_body_refused', 402, true],
    ['tokenpak_guard_hold_already_settled', 402, false],
    ['tokenpak_guard_replay_route_mismatch', 402, true],
    ['tokenpak_reroute_unavailable', 402, true],
    ['tokenpak_spend_guard_blocked', 402, true],
    ['tokenpak_spend_guard_cancelled', 402, true],
    ['tokenpak_spend_guard_estimate', 402, true],
    ['tokenpak_spend_guard_hard_blocked', 402, false],
    ['tokenpak_spend_guard_pending', 402, true],
    ['tokenpak_spend_guard_reprompt', 402, true],
    ['tokenpak_spend_guard_reservation_blocked', 402, true],
    ['tokenpak_spend_guard_rolling_cap_blocked', 402, false],
    ['tokenpak_spend_guard_unavailable', 503, true],
  ])('%s has a typed error', (type, status, byDefault) => {
    for (const sent of [undefined, true, false]) {
      const error = { type, message: 'Not sent.', retryable: sent };
      const found = parseControlPlaneError(status, { error }) as SpendGuardBlockedError;
      expect(found).toBeInstanceOf(SpendGuardBlockedError);
      expect(found.errorType).toBe(type);
      expect(found.statusCode).toBe(status);
      expect(found.retryable).toBe(sent ?? byDefault);
      expect(parseControlPlaneError(500, { error })).toBeNull();
    }
    const own = { error: { type: 'service_unavailable', message: 'Busy.' } };
    expect(parseControlPlaneError(status, own)).toBeNull();
  });

  test('only true is a promise that the request can pass', () => {
    const read = (type: string, retryable: unknown) =>
      parseControlPlaneError(402, { error: { type, retryable } }) as SpendGuardBlockedError;
    for (const sent of [null, 'false', 'true', 1, 0, '', [], {}]) {
      expect(read('tokenpak_spend_guard_blocked', sent).retryable).toBe(false);
      expect(read('tokenpak_spend_guard_blocked', sent).isHardStop).toBe(true);
    }
    expect(read('tokenpak_spend_guard_blocked', undefined).retryable).toBe(true);
    expect(read('tokenpak_spend_guard_rolling_cap_blocked', undefined).retryable).toBe(false);
  });

  test('a reroute answer keeps its directive, and the default has the official form', () => {
    const read = (fields: object) =>
      parseControlPlaneError(402, {
        error: { type: 'tokenpak_reroute_recommended', ...fields },
      }) as SessionRerouteError;
    expect(read({}).bypassDirective).toBe('[TPK: reroute=skip]');
    for (const sent of ['[TIP: reroute=skip]', '[TPK: reroute=skip]']) {
      expect(read({ bypass_directive: sent }).bypassDirective).toBe(sent);
    }
  });

  test('an explicit null directive is empty, and an explicit false is kept', () => {
    const read = (fields: object) =>
      parseControlPlaneError(402, {
        error: { type: 'tokenpak_reroute_recommended', ...fields },
      }) as SessionRerouteError;
    const subagent = read({ bypass_directive: null, retryable: false });
    expect([subagent.bypassDirective, subagent.wireRetryable]).toEqual(['', false]);
    expect(subagent.retryable).toBe(true); // Until a major version.
    const sent = { type: 'tokenpak_reroute_recommended', bypass_directive: null, retryable: false };
    expect(subagent.cause).toEqual({ error: sent });
    // An answer of an earlier proxy, and one with each field alone.
    expect([read({}).bypassDirective, read({}).wireRetryable]).toEqual(['[TPK: reroute=skip]', true]);
    expect(read({ bypass_directive: null }).wireRetryable).toBe(true);
    expect(read({ retryable: false }).bypassDirective).toBe('[TPK: reroute=skip]');
    expect(read({ retryable: true }).wireRetryable).toBe(true);
    for (const sent of [null, 'false', 'true', 1, 0]) {
      expect(read({ retryable: sent }).wireRetryable).toBe(false);
    }
  });

  test('a caller that makes the error itself needs no new field', () => {
    const error = new SessionRerouteError('Paused.', {
      action: 'reroute',
      cacheState: 'warm',
      continueHorizonUsd: 1,
      coldStartHorizonUsd: 0.5,
      savingsUsd: 0.5,
      savingsPct: 50,
      tokensShed: 100,
      reasons: [],
      bypassDirective: '[TPK: reroute=skip]',
    });
    expect(error.wireRetryable).toBe(true);
  });

  test.each([0, 1e-7, 0.004, 0.009, 1.999, 2.5, 100])('sends the cost limit %d as it is', (cost) => {
    const sent = /^\[TIP: max=\$(\S+)\]$/.exec(tipDirective({ maxCostUsd: cost }));
    expect(Number(sent?.[1])).toBe(cost);
  });

  test.each([NaN, Infinity, -Infinity])('refuses the limit %d', (limit) => {
    expect(() => tipDirective({ maxCostUsd: limit })).toThrow('finite');
    expect(() => tipDirective({ maxTokens: limit })).toThrow('finite');
  });

  test('parseRerouteHeaders & tipDirective helpers work cleanly', () => {
    const summary = parseRerouteHeaders({
      'X-TokenPak-Reroute': 'warn_reroute',
      'X-TokenPak-Reroute-Savings-USD': '0.275',
      'X-TokenPak-Reroute-Savings-Pct': '64.5',
      'X-TokenPak-Reroute-Cache-State': 'expired',
      'X-TokenPak-Reroute-Topic-Drift': 'topic_pivot',
      'X-TokenPak-Reroute-Handoff-Pak': '/tmp/handoff.pak.json',
    });
    expect(summary).toEqual({
      action: 'warn_reroute',
      savingsUsd: 0.275,
      savingsPct: 64.5,
      cacheState: 'expired',
      topicDrift: 'topic_pivot',
      handoffPakPath: '/tmp/handoff.pak.json',
    });
    expect(parseRerouteHeaders({})).toBeNull();

    expect(
      tipDirective({ allow: 'once', reroute: 'skip', maxCostUsd: 2.5, reason: 'planned' })
    ).toBe('[TIP: allow=once max=$2.5 reroute=skip reason="planned"]');
    expect(prependTipDirective('Run migrations', { bypass: true })).toBe(
      '[TIP: bypass=on] Run migrations'
    );
  });
});

describe.each([
  [
    'src',
    {
      TokenPakControlClient,
      TokenPakError,
      prependTipDirective,
      prependTpkDirective,
      tipDirective,
      tpkDirective,
    },
  ],
  ['dist', built],
])('the directive of a client (%s)', (_name, sdk) => {
  const TIP = '[TIP: max=$5]';
  const TPK = '[TPK: max=$5]';
  const CLEAR = '{"version":"1.41.0"}';
  let server: http.Server;
  let answers: Array<[number, string] | null> = [];
  const ON = '{"config":{"enabled":true}}';
  let guard: [number, string] = [200, ON];
  let asked = 0;
  let client: InstanceType<typeof sdk.TokenPakControlClient>;

  beforeAll((done) => {
    server = http.createServer((req, res) => {
      const ofGuard = req.url === '/v1/spend-guard/summary?hours=1';
      asked += ofGuard ? 1 : 0;
      const answer = ofGuard ? guard : req.url === '/health' ? answers.shift() : undefined;
      if (!answer) {
        req.socket.destroy();
        return;
      }
      res.writeHead(answer[0], { 'Content-Type': 'application/json' });
      res.end(answer[1]);
    });
    server.listen(0, '127.0.0.1', done);
  });
  afterAll((done) => {
    server.close(done);
  });
  beforeEach(() => {
    const { port } = server.address() as AddressInfo;
    guard = [200, ON];
    asked = 0;
    client = new sdk.TokenPakControlClient({ baseUrl: `http://127.0.0.1:${port}` });
  });

  test.each([
    ...['1.38.0', '1.38', '1.38.0.post1', '1.38.0+local.1', '1.38.1rc1'].map((v) => [v, TPK]),
    ...['1.39.2', '1.41.0rc1', '1.41.0.dev3+g1a2b3c', '1.100.0', '2.0.0'].map((v) => [v, TPK]),
    ...['1.38.0.dev1', '1.38.0a1', '1.38.0rc1', '1.37.1', '1.37.1.post1'].map((v) => [v, TIP]),
    ...['1.36.0', '1.4.0', '1.5.38', '0.99.0', '', ' ', 'unknown', '1.x'].map((v) => [v, TIP]),
    ...['1.41.0 or 1.37.1', '1.41.0\n1.37.1', '1.41.0\n', '1.41.0\ud800'].map((v) => [v, TIP]),
    ...[null, true, 141, 1.41, ['1.41.0'], { version: '1.41.0' }].map((v) => [v, TIP]),
  ])('has the form that a proxy of version %j reads', async (version, expected) => {
    answers = [[200, JSON.stringify({ version })]];
    expect(await client.tpkDirective({ maxCostUsd: 5 })).toBe(expected);
    expect(answers).toEqual([]);
  });

  test.each<{ answer: [number, string] | null }>([
    { answer: null },
    ...['', '1.41.0', '"1.41.0"', 'null', '{"status":"ok"}', `[${CLEAR}]`].map((text) => ({
      answer: [200, text] as [number, string],
    })),
    ...[307, 401, 402, 403, 404, 503].map((status) => ({ answer: [status, CLEAR] as [number, string] })),
  ])('has the earlier form without a clear answer: %j', async ({ answer }) => {
    answers = [answer, answer, [200, CLEAR]];
    guard = [200, '{"config":{"enabled":false}}'];
    await expect(client.tpkDirective({ maxCostUsd: 5 })).rejects.toThrow('guard of this proxy is off');
    guard = [200, ON];
    expect(await client.tpkDirective({ maxCostUsd: 5 })).toBe(TIP);
    expect(await client.tpkDirective({ maxCostUsd: 5 })).toBe(TPK); // It asked again.
  });

  test('keeps the limit when an earlier proxy takes the place of a later one', async () => {
    answers = ['1.41.0', '1.41.0', '1.37.1'].map((version) => [200, JSON.stringify({ version })]);
    const written: string[] = [];
    for (let i = 0; i < 4; i += 1) {
      written.push(await client.tpkDirective({ maxCostUsd: 5 }));
    }
    // The last one came without a question: the client remembers the earlier version.
    expect(written).toEqual([TPK, TPK, TIP, TIP]);
    expect(answers).toEqual([]);
  });

  test.each(['1.41.0', '1.37.1', 'unknown'])(
    'is an error if the guard of a proxy of version %s is off',
    async (version) => {
      guard = [200, '{"config":{"enabled":false}}'];
      const health: [number, string] = [200, JSON.stringify({ version })];
      const off = [{ estimate: true }, { maxCostUsd: 5 }, { maxCostUsd: 5, reroute: 'skip' as const }];
      for (const options of [...off, { reroute: 'skip' as const, reason: 'private' }]) {
        answers = [health];
        const refused = client.tpkDirective(options);
        await expect(refused).rejects.toThrow('guard of this proxy is off');
        await expect(refused).rejects.toBeInstanceOf(sdk.TokenPakError);
      }
      expect(asked).toBe(4); // It asks each time, also a proxy whose version it remembers.
      // Session Reroute reads this one without the guard.
      answers = [health];
      expect((await client.tpkDirective({ reroute: 'skip' })).slice(4)).toBe(': reroute=skip]');
      expect(asked).toBe(4);
      guard = [200, ON];
      answers = [health];
      expect(await client.tpkDirective({ maxCostUsd: 5 })).toBe(version === '1.41.0' ? TPK : TIP);
    }
  );

  test.each([
    ...['', '[]', 'null', '{}', '{"config":[]}', '{"config":{}}'].map((text) => ({ answer: [200, text] })),
    ...['true', 'null', '0', '"off"'].map((text) => ({ answer: [200, `{"config":{"enabled":${text}}}`] })),
    ...[302, 401, 402, 404, 503].map((status) => ({ answer: [status, '{"config":{"enabled":false}}'] })),
  ])('comes without an error if the proxy does not say that its guard is off: %j', async ({ answer }) => {
    guard = answer as [number, string];
    answers = [[200, CLEAR]];
    expect(await client.tpkDirective({ maxCostUsd: 5 })).toBe(TPK);
  });

  test('differs from the one of the function only in its name', async () => {
    const options: TpkDirectiveOptions = { allow: 'once', maxCostUsd: 0.004, reason: 'a [TIP: b' };
    answers = [[200, CLEAR]];
    const written = await client.tpkDirective(options);
    expect(written).toBe('[TPK:' + sdk.tpkDirective(options).slice('[TIP:'.length));
    answers = [[200, CLEAR]];
    await expect(client.tpkDirective({})).rejects.toThrow('at least one');
    await expect(client.tpkDirective({ maxCostUsd: NaN })).rejects.toThrow('finite');
    expect(answers).toHaveLength(1); // Without a directive there is no question.
  });

  // The Python tests read the same table: a reason, and what the directive says.
  test.each(REASONS)('no part of a reason leaves the directive: %j', async (reason, said) => {
    const expected = `[TIP: max=$5 reason="${said}"]`;
    const options = { maxCostUsd: 5, reason };
    expect(sdk.tpkDirective(options)).toBe(expected);
    expect(sdk.prependTpkDirective('hello', options)).toBe(`${expected} hello`);
    answers = [[200, CLEAR]];
    expect(await client.tpkDirective(options)).toBe(expected.replace('TIP', 'TPK'));
  });

  test('the earlier names are the same functions and the same type', () => {
    expect(sdk.tipDirective).toBe(sdk.tpkDirective);
    expect(sdk.prependTipDirective).toBe(sdk.prependTpkDirective);
    const options: TipDirectiveOptions = { maxCostUsd: 5 } satisfies TpkDirectiveOptions;
    expect(sdk.prependTpkDirective('hello', options)).toBe(`${TIP} hello`);
  });
});
