import axios, { AxiosError, InternalAxiosRequestConfig } from 'axios';
import { TokenPakConfig, TokenPakHttpClient, TokenPakTimeoutError } from '../src';

describe('SDK request timeout errors', () => {
  const createAxios = axios.create;

  afterEach(() => jest.restoreAllMocks());

  const requests = {
    GET: (client: TokenPakHttpClient) => client.get('/status'),
    POST: (client: TokenPakHttpClient) => client.post('/compress', {}),
    health: (client: TokenPakHttpClient) => client.health(),
  };

  const timeouts: [string, TokenPakConfig | undefined, number][] = [
    ['configured', { timeout: 1250 }, 1250],
    ['default', undefined, 30_000],
  ];

  describe.each(Object.entries(requests))('%s', (_method, request) => {
    test.each(timeouts)('reports the %s timeout', async (_case, config, timeout) => {
      const adapter = jest.fn(async (options: InternalAxiosRequestConfig) => {
        if (_method === 'POST') {
          throw new AxiosError('timeout exceeded', 'ETIMEDOUT', options);
        }
        throw new AxiosError('request aborted', 'ECONNABORTED', options);
      });
      jest.spyOn(axios, 'create').mockImplementation((options) =>
        createAxios({ ...options, adapter })
      );

      const result = request(new TokenPakHttpClient(config));

      await expect(result).rejects.toBeInstanceOf(TokenPakTimeoutError);
      await expect(result).rejects.toMatchObject({ message: `Request timed out after ${timeout}ms` });
      expect(adapter).toHaveBeenCalledTimes(1);
      expect(adapter).toHaveBeenCalledWith(expect.objectContaining({ timeout }));
    });
  });
});
