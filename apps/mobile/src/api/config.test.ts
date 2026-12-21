// The session's first `/v1/config` also wakes a sleeping server (CL-104): it waits up to
// `WAKE_CONFIG_TIMEOUT_MS` (a Render free instance takes about a minute after 15 idle minutes),
// retries once after `WAKE_RETRY_DELAY_MS` on a network error or timeout, and only then shows the
// tier as 'unknown'. Later refreshes keep the client's default 30 s.

import type { ApiClient, RequestOptions } from '@/api/client';
import {
  ensureServerConfig,
  refreshServerConfig,
  resetServerConfigSession,
  WAKE_CONFIG_TIMEOUT_MS,
  WAKE_RETRY_DELAY_MS,
} from '@/api/config';
import { ApiError } from '@/api/errors';
import type { ServerConfig } from '@/api/types';
import { useSession } from '@/store/session';

jest.mock('@react-native-async-storage/async-storage', () =>
  jest.requireActual('@react-native-async-storage/async-storage/jest/async-storage-mock'),
);

const CONFIG = {
  api_version: '0.1.0',
  contract_version: 1,
  provider: 'gemini',
  data_use_tier: 'paid',
  features: { real_documents_allowed: true, demo_samples: true },
  limits: {},
  consent_version: '2026-10-04',
  client_timeouts: { analyze_s: 405, troubleshoot_s: 405, language_pack_s: 405, chat_s: 405, default_s: 30 },
} as unknown as ServerConfig;

type Answer = ServerConfig | ApiError;

/** A client whose `getConfig` plays `answers` in order and records each call's options. */
function scriptedClient(answers: Answer[]): { client: ApiClient; calls: (RequestOptions | undefined)[] } {
  const calls: (RequestOptions | undefined)[] = [];
  const client = {
    getConfig: jest.fn(async (opts?: RequestOptions) => {
      calls.push(opts);
      const next = answers.shift();
      if (!next) throw new Error('unexpected extra getConfig call');
      if (next instanceof ApiError) throw next;
      return next;
    }),
  } as unknown as ApiClient;
  return { client, calls };
}

const network = () => new ApiError({ code: 'network', status: 0 });
const timeout = () => new ApiError({ code: 'timeout', status: 0 });

beforeEach(() => {
  resetServerConfigSession();
  useSession.getState().reset();
});

afterEach(() => {
  jest.useRealTimers();
});

describe('first /v1/config of a session (server wake)', () => {
  it('asks with the long wake timeout and stores the config', async () => {
    const { client, calls } = scriptedClient([CONFIG]);
    await expect(ensureServerConfig(client)).resolves.toEqual(CONFIG);
    expect(calls).toEqual([{ timeoutMs: WAKE_CONFIG_TIMEOUT_MS }]);
    expect(WAKE_CONFIG_TIMEOUT_MS).toBe(90_000);
    expect(useSession.getState().serverConfig).toEqual(CONFIG);
    expect(useSession.getState().tier).toBe('paid');
  });

  it('retries once after about 2 s on a network error, within the same budget', async () => {
    jest.useFakeTimers();
    const { client, calls } = scriptedClient([network(), CONFIG]);
    const tiers: string[] = [];
    const unsubscribe = useSession.subscribe((s) => tiers.push(s.tier));
    const pending = ensureServerConfig(client);
    await jest.advanceTimersByTimeAsync(WAKE_RETRY_DELAY_MS - 1);
    expect(calls).toHaveLength(1);
    await jest.advanceTimersByTimeAsync(1);
    await expect(pending).resolves.toEqual(CONFIG);
    unsubscribe();
    expect(calls).toHaveLength(2);
    expect(calls[1]?.timeoutMs).toBeGreaterThan(80_000);
    expect(calls[1]?.timeoutMs).toBeLessThanOrEqual(WAKE_CONFIG_TIMEOUT_MS - WAKE_RETRY_DELAY_MS);
    expect(tiers).not.toContain('unknown'); // never flashed 'unknown' between the two tries
    expect(useSession.getState().tier).toBe('paid');
  });

  it("shows the tier as 'unknown' only after the retry also fails", async () => {
    jest.useFakeTimers();
    const { client, calls } = scriptedClient([network(), timeout()]);
    useSession.getState().setTier('paid');
    const pending = ensureServerConfig(client);
    await jest.advanceTimersByTimeAsync(WAKE_RETRY_DELAY_MS - 1);
    expect(useSession.getState().tier).toBe('paid');
    await jest.advanceTimersByTimeAsync(1);
    await expect(pending).resolves.toBeNull();
    expect(calls).toHaveLength(2);
    expect(useSession.getState().tier).toBe('unknown');
  });

  it('a first try that used the whole wake budget is not retried', async () => {
    jest.useFakeTimers();
    const { client, calls } = scriptedClient([]);
    (client.getConfig as jest.Mock).mockImplementationOnce(async (opts?: RequestOptions) => {
      calls.push(opts);
      await new Promise((r) => setTimeout(r, WAKE_CONFIG_TIMEOUT_MS));
      throw timeout();
    });
    const pending = ensureServerConfig(client);
    await jest.advanceTimersByTimeAsync(WAKE_CONFIG_TIMEOUT_MS + WAKE_RETRY_DELAY_MS);
    await expect(pending).resolves.toBeNull();
    expect(calls).toHaveLength(1);
    expect(useSession.getState().tier).toBe('unknown');
  });

  it('an HTTP error answer is not retried (the server is awake)', async () => {
    const { client, calls } = scriptedClient([new ApiError({ code: 'internal', status: 500 })]);
    await expect(ensureServerConfig(client)).resolves.toBeNull();
    expect(calls).toHaveLength(1);
    expect(useSession.getState().tier).toBe('unknown');
  });
});

describe('later refreshes', () => {
  it('keep the default timeout and no retry', async () => {
    const { client, calls } = scriptedClient([network()]);
    await expect(refreshServerConfig(client)).resolves.toBeNull();
    expect(calls).toEqual([undefined]);
    expect(useSession.getState().tier).toBe('unknown');
  });
});
