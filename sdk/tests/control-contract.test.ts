import http from 'node:http';
import { AddressInfo } from 'node:net';
import * as source from '../src';
import * as built from '../dist';

describe.each([['source', source], ['package', built]] as const)(
  'local proxy contract (%s)',
  (_, sdk) => {
    let server: http.Server;
    let baseUrl: string;
    let body: Record<string, unknown>;
    let session: string | undefined;
    let path: string;

    beforeAll(async () => {
      server = http.createServer((req, res) => {
        const chunks: Buffer[] = [];
        req.on('data', (chunk) => chunks.push(chunk));
        req.on('end', () => {
          body = JSON.parse(Buffer.concat(chunks).toString() || '{}');
          session = req.headers['x-tokenpak-session'] as string | undefined;
          path = req.url!;
          res.setHeader('content-type', 'application/json');
          if (path === '/redirect/health') {
            res.writeHead(307, {location: '/health'});
            res.end();
            return;
          }
          if (body.session_id && session && body.session_id !== session) {
            res.statusCode = 400;
            res.end('{"error":"session_id conflicts with the stable session header"}');
            return;
          }
          res.end('{}');
        });
      });
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      baseUrl = 'http://127.0.0.1:' + (server.address() as AddressInfo).port;
    });

    afterAll(async () => {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    });

    test('health follows local route redirects', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl: baseUrl + '/redirect'});
      await client.health();
      expect(path).toBe('/health');
    });

    test('uses the fields the proxy reads and keeps the dry run local', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl, sessionId: 'default'});
      await client.reroute({
        model: 'm', messages: [], sessionId: 'editor',
        cacheWarmth: 'expired', emitHandoffPak: false, horizonTurns: 3,
      });
      expect(session).toBe('editor');
      expect(body).toEqual({
        model: 'm', messages: [], session_id: 'editor', horizon_turns: 3,
        cache_state: 'expired', include_handoff: false,
      });
      await client.reroute({model: 'm', messages: []});
      expect(session).toBe('default');
      expect(body).not.toHaveProperty('include_handoff');
      expect(body).not.toHaveProperty('cache_state');
    });

    test('does not mix session IDs or reuse a previous override', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl, sessionId: 'default'});
      for (const sessionId of ['editor', '', undefined]) {
        await client.sessionEconomics({sessionId});
        const expected = sessionId ?? 'default';
        expect(session).toBe(expected || undefined);
        expect(body).toEqual(expected ? {session_id: expected} : {});
        await client.forecast({model: 'm', messages: [], sessionId});
        expect(session).toBe(expected || undefined);
        await client.reroute({model: 'm', messages: [], sessionId});
        expect(session).toBe(expected || undefined);
      }
    });

    test('counts tool schemas, preserves global filters, and uses deep health', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl, sessionId: 'app'});
      const request = {model: 'm', messages: [], system: 'review', tools: [{name: 'git'}]};
      await client.countTokens(request);
      expect(body).toEqual(request);
      expect(path).toBe('/v1/messages/count_tokens');
      await client.health(true);
      expect(path).toBe('/health?deep=true');
      await client.stats();
      expect(path).toBe('/stats');
      await client.savings();
      expect(path).toBe('/savings');
      await client.cacheAudit({hours: null});
      expect(path).toBe('/v1/cache-audit?hours=all');
      await client.handoffs({sessionId: 'specific'});
      expect(path).toContain('session_id=specific');
    });

    test.each([
      ['blocked', true], ['hard_blocked', false], ['unavailable', true],
      ['rolling_cap_blocked', false], ['reservation_blocked', true],
      ['pending', true], ['reprompt', true],
    ] as const)('recognizes %s responses', (suffix, retryable) => {
      const type = 'tokenpak_spend_guard_' + suffix;
      for (const raw of [{type}, {error: {type}}]) {
        const err = sdk.parseControlPlaneError(402, raw);
        expect(err).toBeInstanceOf(sdk.SpendGuardBlockedError);
        expect(err).toMatchObject({errorType: type, retryable, isHardStop: !retryable});
        expect(sdk.parseControlPlaneError(400, raw)).toBeNull();
      }
      expect(sdk.parseControlPlaneError(402, {type: 'other'})).toBeNull();
    });

    test('handles partial reroute metadata without reporting invalid amounts', () => {
      const err = sdk.parseControlPlaneError(402, {
        type: 'tokenpak_reroute_recommended', savings_usd: 'bad', tokens_shed: -1,
        break_even_turns: 1.5, reasons: [1, 'pivot'], topic_drift: [],
      });
      expect(err).toMatchObject({savingsUsd: 0, tokensShed: 0, breakEvenTurns: null,
        reasons: ['pivot'], topicDrift: {}});
    });

    test('formats estimate and cancellation options and keeps source indentation', () => {
      expect(sdk.prependTipDirective('    return subtotal', {estimate: true}))
        .toBe('[TIP: estimate=on]     return subtotal');
      expect(sdk.prependTipDirective('', {cancel: true})).toBe('[TIP: cancel=on]');
      expect(() => sdk.tipDirective({})).toThrow(/at least one/);
      expect(sdk.parseRerouteHeaders({'x-tokenpak-reroute': undefined})).toBeNull();
    });

    test('preserves sub-cent caps and both constraints', () => {
      expect(sdk.tipDirective({maxTokens: 900, maxCostUsd: 0.0015, bypass: false}))
        .toBe('[TIP: bypass=off max=$0.0015 max=900_tokens]');
      expect(sdk.tipDirective({reason: 'build [app] "UI"'}))
        .toBe('[TIP: reason="build [app \'UI\'"]');
    });
    test.each([NaN, Infinity, -Infinity, -1, true, null, [], {}, '4'])(
      'rejects invalid directive numbers %p', (value) => {
        expect(() => sdk.tipDirective({maxCostUsd: value as number})).toThrow(/maxCostUsd/);
        expect(() => sdk.tipDirective({maxTokens: value as number})).toThrow(/maxTokens/);
      }
    );
    test('validates the runtime directive vocabulary', () => {
      for (const [key, value] of Object.entries({
        allow: 'sometimes', reroute: 'maybe', bypass: 'off', estimate: 'on',
        cancel: 0, reason: '\ud800',
      })) {
        expect(() => sdk.tipDirective({[key]: value})).toThrow(new RegExp(key));
      }
      expect(sdk.tipDirective({reason: '🐳'})).toContain('🐳');
    });

    test('validates options before submitting to the proxy', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl});
      const input = {model: 'm', messages: []};
      await expect(client.handoffs({limit: 1.2})).rejects.toThrow(/limit/);
      await expect(client.cacheAudit({hours: -1})).rejects.toThrow(/hours/);
      await expect(client.forecast({...input, maxTokens: 1.5})).rejects.toThrow(/maxTokens/);
      for (const [key, value] of Object.entries({
        horizonTurns: 0, historyTokens: -1, systemTokens: Number.MAX_SAFE_INTEGER + 1,
        cacheWarmth: 'medium', emitHandoffPak: 'false', drift: 1.5,
      })) {
        await expect(client.reroute({...input, [key]: value})).rejects.toThrow(new RegExp(key));
      }
      await expect(client.reroute({...input, horizonTurns: 1001})).rejects.toThrow(/horizonTurns/);
      await client.reroute({...input, maxTokens: 300});
      expect(body.max_tokens).toBe(300);
      for (const drift of [NaN, Infinity, -0.1]) {
        await expect(client.reroute({...input, drift})).rejects.toThrow(/drift/);
      }
    });

    test('extras cannot silently replace explicit control options', async () => {
      const client = new sdk.TokenPakControlClient({baseUrl});
      const input = {model: 'm', messages: [], extra: {
        model: 'wrong', messages: [{}], max_tokens: 50, include_handoff: true,
        session_id: 'wrong', custom: 1,
      }};
      await client.forecast({...input, maxTokens: 0, sessionId: ''});
      expect(body).toMatchObject({model: 'm', messages: [], max_tokens: 0, custom: 1});
      expect(body).not.toHaveProperty('session_id');
      await client.reroute({...input, historyTokens: 0, drift: 0, emitHandoffPak: false, sessionId: ''});
      expect(body).toMatchObject({model: 'm', messages: [], drift: 0, history_tokens: 0, include_handoff: false});
      expect(body).not.toHaveProperty('session_id');
    });

    test('does not truncate or round token ceilings', () => {
      for (const maxTokens of [2.5, Number.MAX_SAFE_INTEGER + 1]) {
        expect(() => sdk.tipDirective({maxTokens})).toThrow(/maxTokens/);
      }
    });
  }
);
