import { createServer, IncomingHttpHeaders, Server } from 'node:http';
import { TokenPakError, TokenPakHttpClient } from '../src';

describe('TokenPakHttpClient over HTTP', () => {
  const link = '</items?page=2>; rel="next"';
  const expectedHeaders = {
    'content-type': 'application/json',
    'x-api-key': 'dummy',
    'x-trace': 'dummy-trace',
    link,
  };
  const readResult = { items: ['first'] };
  const createResult = { id: 'second' };
  let server: Server;
  let client: TokenPakHttpClient;
  let requests: Array<{
    method: string | undefined;
    url: string | undefined;
    headers: IncomingHttpHeaders;
    body: string;
  }>;

  beforeEach(async () => {
    jest.replaceProperty(process, 'env', { ...process.env, no_proxy: '127.0.0.1' });
    requests = [];
    server = createServer((request, response) => {
      request.setEncoding('utf8');
      let body = '';
      request.on('data', (chunk: string) => {
        body += chunk;
      });
      request.on('end', () => {
        requests.push({ method: request.method, url: request.url, headers: request.headers, body });
        response.setHeader('Content-Type', 'application/json');
        if (request.url === '/missing') {
          response.statusCode = 404;
          response.end(JSON.stringify({ error: 'Item not found' }));
        } else if (request.method === 'POST') {
          response.statusCode = 201;
          response.end(JSON.stringify(createResult));
        } else {
          response.end(JSON.stringify(readResult));
        }
      });
    });
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', () => {
        server.off('error', reject);
        resolve();
      });
    });
    const address = server.address();
    if (!address || typeof address === 'string') {
      throw new Error('Expected a TCP address for the HTTP fixture');
    }
    client = new TokenPakHttpClient({
      baseUrl: `http://127.0.0.1:${address.port}`,
      apiKey: 'dummy',
      headers: { 'X-Trace': 'dummy-trace', Link: link },
    });
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    if (!server?.listening) return;
    await new Promise<void>((resolve, reject) => {
      server.close((error) => (error ? reject(error) : resolve()));
      server.closeAllConnections();
    });
  });

  test('sends GET headers including the literal Link value and returns JSON data', async () => {
    await expect(client.get('/items?page=1')).resolves.toEqual(readResult);
    expect(requests).toEqual([{
      method: 'GET',
      url: '/items?page=1',
      headers: expect.objectContaining(expectedHeaders),
      body: '',
    }]);
  });

  test('sends POST headers and a JSON body and returns JSON data', async () => {
    const payload = { name: 'second', tags: ['sample'] };
    await expect(client.post('/items', payload)).resolves.toEqual(createResult);
    expect(requests).toEqual([{
      method: 'POST',
      url: '/items',
      headers: expect.objectContaining(expectedHeaders),
      body: expect.any(String),
    }]);
    expect(JSON.parse(requests[0].body)).toEqual(payload);
  });

  test('maps an HTTP error response to TokenPakError with its status', async () => {
    const result = client.get('/missing');
    await expect(result).rejects.toBeInstanceOf(TokenPakError);
    await expect(result).rejects.toMatchObject({ name: 'TokenPakError', statusCode: 404 });
  });
});
