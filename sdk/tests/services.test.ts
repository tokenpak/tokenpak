import http from 'node:http';
import { AddressInfo } from 'node:net';
import * as source from '../src';
import * as built from '../dist';

describe.each([['source', source], ['package', built]] as const)('HTTP services (%s)', (_, sdk) => {
  let server: http.Server;
  let baseUrl: string;
  let status: number;
  let reply: unknown;
  let request: { method: string; url: string; body: unknown } | undefined;
  const messages = [{ role: 'user' as const, content: 'Where is search defined?' }];

  beforeAll(async () => {
    jest.replaceProperty(process, 'env', { ...process.env, no_proxy: '127.0.0.1' });
    server = http.createServer((req, res) => {
      const data: Buffer[] = [];
      req.on('data', (chunk) => data.push(chunk));
      req.on('end', () => {
        request = {
          method: req.method!,
          url: req.url!,
          body: JSON.parse(Buffer.concat(data).toString() || 'null'),
        };
        res.writeHead(status, { 'content-type': 'application/json' });
        res.end(JSON.stringify(reply));
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    baseUrl = 'http://127.0.0.1:' + (server.address() as AddressInfo).port;
  });

  beforeEach(() => {
    status = 200;
    reply = {};
    request = undefined;
  });

  afterAll(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    jest.restoreAllMocks();
  });

  test('sends all compression settings and returns estimates', async () => {
    const engine = new sdk.CompressionEngine({ baseUrl });
    reply = { original_text: 'long', compressed_text: 'short', original_tokens: 20,
      compressed_tokens: 10, savings_pct: 50, cache_hit: true, elapsed_ms: 1 };
    await expect(engine.compress('long', { targetTokens: 10, cache: false,
      preserveCode: false, preserveStructure: false })).resolves.toEqual({
      originalText: 'long', compressedText: 'short', originalTokens: 20, compressedTokens: 10,
      savingsPct: 50, cacheHit: true, elapsedMs: 1,
    });
    expect(request).toEqual({ method: 'POST', url: '/compress', body: { text: 'long',
      target_tokens: 10, strategy: 'heuristic', cache: false,
      preserve_code: false, preserve_structure: false } });
  });

  test('reads conversation stats from the example API and supports total_savings', async () => {
    const engine = new sdk.CompressionEngine({ baseUrl });
    reply = { messages, stats: { original_tokens: 15, compressed_tokens: 12, savings_pct: 20,
      turns_compressed: 1, turns_kept_intact: 0 } };
    await expect(engine.compressConversation(messages, { keepRecent: 0, targetTokens: 12 }))
      .resolves.toEqual({ messages, totalSavings: 3 });
    expect(request).toEqual({ method: 'POST', url: '/compress/conversation',
      body: { messages, keep_recent: 0, target_tokens: 12 } });
    reply = { messages, total_savings: 0 };
    await expect(engine.compressConversation(messages)).resolves.toEqual({ messages, totalSavings: 0 });
    expect(request?.body).toEqual({ messages, keep_recent: 3, target_tokens: 4000 });
    reply = { messages, stats: { original_tokens: 10, compressed_tokens: 12 } };
    await expect(engine.compressConversation(messages)).resolves.toEqual({ messages, totalSavings: 0 });
  });

  test.each([{ messages }, { messages, total_savings: 'many' },
    { messages, stats: { original_tokens: 8 } }, { total_savings: 10 }])(
    'rejects incomplete conversation responses %j', async (bad) => {
      reply = bad;
      await expect(new sdk.CompressionEngine({ baseUrl }).compressConversation(messages))
        .rejects.toBeInstanceOf(sdk.TokenPakError);
    }
  );

  test('rejects a malformed cache record separately from a missing value', async () => {
    reply = {value: 0};
    await expect(new sdk.CacheManager({baseUrl}).get('file')).rejects.toThrow(/Invalid cache entry/);
    status = 503;
    await expect(new sdk.TokenPakControlClient({baseUrl}).stats())
      .rejects.toMatchObject({statusCode: 503});
  });

  test('stores, reads and expires cache entries, including empty strings', async () => {
    const cache = new sdk.CacheManager({ baseUrl });
    await cache.set('src/main.ts', '');
    expect(request?.body).toEqual({ key: 'src/main.ts', value: '', ttl: 0 });
    reply = { value: '' };
    await expect(cache.get('src/main.ts')).resolves.toBe('');
    expect(request?.url).toBe('/cache/src%2Fmain.ts');
    await expect(cache.delete('src/main.ts')).resolves.toBe(true);
    expect(request?.url).toBe('/cache/src%2Fmain.ts/delete');
    await cache.clear();
    expect(request?.url).toBe('/cache/clear');
    reply = { total_entries: 1, hit_rate: 0.25, total_hits: 1, total_misses: 3, memory_usage_bytes: 20 };
    await expect(cache.stats()).resolves.toEqual({
      totalEntries: 1, hitRate: 0.25, totalHits: 1, totalMisses: 3, memoryUsageBytes: 20,
    });
  });

  test('registers, lists and removes reusable code with its metadata', async () => {
    const blocks = new sdk.BlockRegistry({ baseUrl });
    const input = { id: 'search?#', type: 'code + test', content: 'search()', metadata: { file: 'x.ts' } };
    const block = { ...input, tokenCount: 2 };
    reply = { ...input, token_count: 2 };
    await expect(blocks.register(input)).resolves.toEqual(block);
    expect(request?.body).toEqual(input);
    await expect(blocks.get(input.id)).resolves.toEqual(block);
    expect(request?.url).toBe('/blocks/search%3F%23');
    reply = [reply];
    await expect(blocks.list(input.type)).resolves.toEqual([block]);
    expect(request?.url).toBe('/blocks?type=code%20%2B%20test');
    await expect(blocks.delete(input.id)).resolves.toBe(true);
    expect(request?.url).toBe('/blocks/search%3F%23/delete');
    reply = { total_blocks: 1, total_tokens: 2, blocks_by_type: { code: 1 } };
    await expect(blocks.stats()).resolves.toEqual({ totalBlocks: 1, totalTokens: 2, blocksByType: { code: 1 } });
  });

  test.each([404, 429, 500])('distinguishes a missing key from a failed request (%i)', async (code) => {
    status = code;
    for (const api of [new sdk.CacheManager({ baseUrl }), new sdk.BlockRegistry({ baseUrl })]) {
      if (code === 404) {
        await expect(api.get('file')).resolves.toBeNull();
        await expect(api.delete('file')).resolves.toBe(false);
      } else {
        await expect(api.get('file')).rejects.toMatchObject({ statusCode: code });
        await expect(api.delete('file')).rejects.toMatchObject({ statusCode: code });
      }
    }
  });

  test('round trips model breakdowns, session IDs and timestamps', async () => {
    const telemetry = new sdk.TelemetryCollector({ baseUrl });
    const event = { timestamp: new Date(123000), sessionId: 'run', eventType: 'call',
      model: 'test + 1', data: { tokens: 10 } };
    await telemetry.record(event);
    expect(request?.body).toEqual({ timestamp: event.timestamp.toISOString(), session_id: 'run',
      event_type: 'call', model: 'test + 1', data: { tokens: 10 } });
    reply = [request?.body];
    await expect(telemetry.list(10, event.model)).resolves.toEqual([event]);
    expect(request?.url).toBe('/telemetry?limit=10&model=test+%2B+1');
    reply = { total_events: 1, total_cost: 0.01, total_tokens_in: 7, total_tokens_out: 3,
      average_latency_ms: 40, model_breakdown: { demo: { calls: 1, cost: 0.01, tokens_in: 7, tokens_out: 3 } } };
    await expect(telemetry.stats()).resolves.toEqual({ totalEvents: 1, totalCost: 0.01,
      totalTokensIn: 7, totalTokensOut: 3, averageLatencyMs: 40,
      modelBreakdown: { demo: { calls: 1, cost: 0.01, tokensIn: 7, tokensOut: 3 } } });
    await telemetry.reset();
    expect(request?.url).toBe('/telemetry/reset');
  });

  test.each([-1, 1.5, NaN, Infinity, 2 ** 53])('rejects invalid counts locally (%s)', async (n) => {
    const engine = new sdk.CompressionEngine({ baseUrl });
    await expect(engine.compress('prompt', { targetTokens: n })).rejects.toThrow(/targetTokens/);
    await expect(engine.compressConversation(messages, { targetTokens: n })).rejects.toThrow(/targetTokens/);
    await expect(engine.compressConversation(messages, { keepRecent: n })).rejects.toThrow(/keepRecent/);
    await expect(new sdk.CacheManager({ baseUrl }).set('k', 'v', n)).rejects.toThrow(/ttl/);
    await expect(new sdk.TelemetryCollector({ baseUrl }).list(n)).rejects.toThrow(/limit/);
    expect(request).toBeUndefined();
  });

  test('checks health on both services and reads the proxy status', async () => {
    reply = { status: 'ok' };
    await expect(new sdk.TokenPakHttpClient({ baseUrl }).health()).resolves.toEqual(reply);
    const control = new sdk.TokenPakControlClient({ baseUrl });
    await expect(control.status()).resolves.toEqual(reply);
    expect(request?.url).toBe('/status');
    await expect(control.stats()).resolves.toEqual(reply);
    expect(request?.url).toBe('/stats');
  });
});
