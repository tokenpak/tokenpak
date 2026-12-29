import http from 'http';
import { AddressInfo } from 'net';
import { inspect } from 'util';
import { TokenPakControlClient, TokenPakError, TokenPakHttpClient } from '../src';

describe('a redirect is an error and is not followed', () => {
  let status = 0;
  let sent = 0;
  let received = 0;
  let baseUrl = '';
  const servers: http.Server[] = [];

  async function listen(handler: http.RequestListener): Promise<string> {
    const server = http.createServer(handler);
    servers.push(server);
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  }

  beforeAll(async () => {
    const other = await listen((_req, res) => {
      received += 1;
      res.end('{}');
    });
    baseUrl = await listen((req, res) => {
      req.resume();
      sent += 1;
      const target = `${other}/next?key=in-the-target`;
      res.writeHead(status, { Location: target });
      res.end(`Go to ${target}`);
    });
  });

  beforeEach(() => {
    sent = received = 0;
  });

  afterAll(() => servers.forEach((server) => server.close()));

  const messages = [{ role: 'user', content: 'private' }];
  const config = { headers: { 'X-Own-Key': 'fixture' } };
  const control = () => new TokenPakControlClient({ baseUrl, ...config });
  const plain = () => new TokenPakHttpClient({ baseUrl, ...config });
  const calls: Array<[string, () => Promise<unknown>]> = [
    ['get', () => plain().get('/health')],
    ['post', () => plain().post('/compress', { text: 'private' })],
    ['health', () => control().health()],
    ['status', () => control().status()],
    ['stats', () => control().stats()],
    ['savings', () => control().savings()],
    ['forecast', () => control().forecast({ model: 'example', messages })],
    ['reroute', () => control().reroute({ model: 'example', messages })],
    ['sessionEconomics', () => control().sessionEconomics()],
    ['countTokens', () => control().countTokens({ model: 'example', messages })],
    ['cacheAudit', () => control().cacheAudit()],
    ['handoffs', () => control().handoffs()],
  ];

  describe.each([301, 302, 303, 307, 308])('HTTP %d', (code) => {
    test.each(calls)('%s', async (_name, call) => {
      status = code;
      const error = await call().catch((err: unknown) => err);
      expect(error).toBeInstanceOf(TokenPakError);
      expect((error as TokenPakError).statusCode).toBe(code);
      expect(inspect(error, { depth: 9 })).not.toContain('in-the-target');
      expect([sent, received]).toEqual([1, 0]);
    });
  });
});
