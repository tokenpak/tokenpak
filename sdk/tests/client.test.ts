import axios, { InternalAxiosRequestConfig } from 'axios';
import { TokenPakHttpClient } from '../src/client';
import { TokenPakConfig } from '../src/types';

describe('SDK redirect credentials', () => {
  const baseUrl = 'https://api.example.test';
  const dummyKey = 'dummy';
  const createAxios = axios.create;

  async function requestConfig(config: TokenPakConfig, path = '/health') {
    const adapter = jest.fn(async (request: InternalAxiosRequestConfig) => ({
      data: {},
      status: 200,
      statusText: 'OK',
      headers: {},
      config: request,
    }));
    const create = jest.spyOn(axios, 'create').mockImplementation((options) =>
      createAxios({ ...options, adapter })
    );

    const client = new TokenPakHttpClient({ baseUrl, ...config });
    await client.get(path);

    expect(create).toHaveBeenCalledWith(expect.objectContaining({ adapter: 'http' }));
    expect(adapter).toHaveBeenCalledTimes(1);
    return adapter.mock.calls[0][0];
  }

  function applyRedirectPolicy(
    request: InternalAxiosRequestConfig,
    href: string,
    headers: Record<string, string>
  ) {
    request.beforeRedirect!(
      { href, headers },
      { headers: {}, statusCode: 302 },
      { headers: {}, url: baseUrl, method: 'GET' }
    );
  }

  afterEach(() => jest.restoreAllMocks());

  test('keeps the configured key on a same-origin redirect', async () => {
    const request = await requestConfig({ apiKey: dummyKey });
    expect(request.headers.get('X-API-Key')).toBe(dummyKey);

    const headers = { 'X-API-Key': dummyKey };
    applyRedirectPolicy(request, 'https://API.example.test:443/status', headers);
    expect(headers).toEqual({ 'X-API-Key': dummyKey });
  });

  test.each([
    'https://other.example.test/status',
    'https://child.api.example.test/status',
    'https://api.example.test:444/status',
    'http://api.example.test/status',
    'invalid URL',
  ])('strips a caller-supplied API key for destination %s', async (destination) => {
    const headers = { 'x-ApI-kEy': dummyKey, 'X-Trace': 'dummy-trace' };
    const request = await requestConfig({ headers });
    expect(request.headers.get('X-API-Key')).toBe(dummyKey);

    const redirectedHeaders = { ...headers };
    applyRedirectPolicy(request, destination, redirectedHeaders);
    expect(redirectedHeaders).toEqual({ 'X-Trace': 'dummy-trace' });

    applyRedirectPolicy(request, baseUrl + '/status', redirectedHeaders);
    expect(redirectedHeaders).toEqual({ 'X-Trace': 'dummy-trace' });
  });

  test('uses the absolute request origin independently of an explicit Host header', async () => {
    const request = await requestConfig(
      { apiKey: dummyKey, headers: { Host: 'api.example.test' } },
      'https://service.example.test/health'
    );
    const headers = { 'X-API-Key': dummyKey };

    applyRedirectPolicy(request, 'https://service.example.test/status', headers);
    expect(headers).toEqual({ 'X-API-Key': dummyKey });

    applyRedirectPolicy(request, baseUrl + '/status', headers);
    expect(headers).toEqual({});
  });
});
