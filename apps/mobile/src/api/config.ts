// API client singleton + `/v1/config` (ARCHITECTURE §3 "config.ts", PRODUCT_SPEC S0).
// The server config is cached in `kv` so server-derived rows (versions, models) can still be shown
// offline marked `state.cached`; but whenever `GET /v1/config` is unreachable the tier is
// `'unknown'` (scan disabled, samples on, S2 "Cannot confirm") even if a cached config exists
// (COMPLIANCE_PRIVACY §3 tier table, PRODUCT_SPEC S2 States).

import { createContext, createElement, useCallback, useContext, useEffect, useState, type ReactNode } from 'react';

import { type ApiClient, createClient } from '@/api/client';
import { ApiError, toApiError } from '@/api/errors';
import type { ServerConfig } from '@/api/types';
import { useI18n } from '@/i18n/store';
import { getInstallId } from '@/lib/ids';
import { env } from '@/lib/platform';
import { consentStore } from '@/storage/consent';
import { kv, KV_KEYS } from '@/storage/kv';
import { currentConsentVersion, type UiTier, useSession } from '@/store/session';

let singleton: ApiClient | null = null;

/**
 * CL-010 (Apple 5.1.1(ii)): the install id is created at consent acceptance, not at first launch
 * and not after "Not now" / "Stop sending papers". Without one the header is simply omitted.
 */
export async function installIdForRequests(): Promise<string | null> {
  const existing = await kv.get(KV_KEYS.installId);
  if (existing) return existing;
  const decision = await consentStore.getDecision();
  if (decision !== 'accepted') return null;
  return getInstallId();
}

export function getClient(): ApiClient {
  if (!singleton) {
    singleton = createClient({
      baseUrl: env.apiUrl,
      getConsentVersion: currentConsentVersion,
      // CL-070: never upload a user's paper before consent, even if a screen forgets its gate.
      refuseUnconsentedUploads: true,
      getInstallId: installIdForRequests,
      appToken: env.appToken || undefined,
      getLanguageTag: () => useI18n.getState().tag,
      // free-ai-providers §4.6: a slow local model must not be cut off by the fixed 120/60/30 s.
      getTimeouts: () => useSession.getState().serverConfig?.client_timeouts ?? null,
    });
  }
  return singleton;
}

/** Tests / developer settings: swap the client (e.g. a new base URL). */
export function setClient(client: ApiClient | null): void {
  singleton = client;
}

const ApiContext = createContext<ApiClient | null>(null);

export function useApi(): ApiClient {
  return useContext(ApiContext) ?? getClient();
}

// --- server config -----------------------------------------------------------------------------

export async function loadCachedServerConfig(): Promise<ServerConfig | null> {
  const cached = await kv.getJSON<ServerConfig>(KV_KEYS.serverConfig);
  if (cached && typeof cached.data_use_tier === 'string') return cached;
  return null;
}

/**
 * The first `/v1/config` of a session also wakes a sleeping server (a Render free instance takes
 * about a minute after 15 idle minutes): it may wait this long, so the wake overlaps with the
 * user choosing or photographing a paper instead of with the reading, and the session learns the
 * server's `client_timeouts` instead of falling back to the fixed 120 s (CL-104).
 */
export const WAKE_CONFIG_TIMEOUT_MS = 90_000;
/** One retry after a network error or timeout, this long after the first attempt failed. */
export const WAKE_RETRY_DELAY_MS = 2_000;

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** `getConfig` for the first fetch of a session: the long wake budget, one retry within it. */
async function getConfigWaking(client: ApiClient): Promise<ServerConfig> {
  const startedAt = Date.now();
  try {
    return await client.getConfig({ timeoutMs: WAKE_CONFIG_TIMEOUT_MS });
  } catch (e) {
    const err = toApiError(e);
    if (err.code !== 'network' && err.code !== 'timeout') throw err;
    // The retry gets what is left of the one wake budget, so an unreachable server shows
    // 'unknown' after about 90 s, never twice that.
    const left = WAKE_CONFIG_TIMEOUT_MS - (Date.now() - startedAt) - WAKE_RETRY_DELAY_MS;
    if (left <= 0) throw err;
    await wait(WAKE_RETRY_DELAY_MS);
    return client.getConfig({ timeoutMs: left });
  }
}

/**
 * GET /v1/config, cache it and push it into the session store. Returns null when unreachable; the
 * tier is then `'unknown'` while any cached config stays in the store for display only.
 * `wake: true` (the session's first fetch, `ensureServerConfig`): `getConfigWaking`, and the tier
 * turns `'unknown'` only after its retry.
 */
export async function refreshServerConfig(
  client: ApiClient = getClient(),
  opts: { wake?: boolean } = {},
): Promise<ServerConfig | null> {
  try {
    const config = opts.wake ? await getConfigWaking(client) : await client.getConfig();
    await kv.setJSON(KV_KEYS.serverConfig, config);
    useSession.getState().setServerConfig(config);
    return config;
  } catch {
    useSession.getState().setTier('unknown');
    return null;
  }
}

export interface ServerConfigState {
  config: ServerConfig | null;
  tier: UiTier;
  /** True while the first network attempt of this session is in flight. */
  loading: boolean;
  error: ApiError | null;
  /** True when `config` came from the device cache and the server has not answered yet. */
  cached: boolean;
  refresh(): Promise<ServerConfig | null>;
}

let firstFetch: Promise<ServerConfig | null> | null = null;

/** Starts the cached-then-network config load once per app session. */
export function ensureServerConfig(client: ApiClient = getClient()): Promise<ServerConfig | null> {
  if (!firstFetch) {
    firstFetch = (async () => {
      const cached = await loadCachedServerConfig();
      if (cached && !useSession.getState().serverConfig) {
        useSession.getState().setServerConfig(cached);
      }
      // A failed refresh sets tier 'unknown' even when a cached config was loaded above. The first
      // fetch waits long enough to wake a sleeping server (`WAKE_CONFIG_TIMEOUT_MS`).
      return refreshServerConfig(client, { wake: true });
    })();
  }
  return firstFetch;
}

/** Forget the once-per-session config load ("Delete everything", tests). */
export function resetServerConfigSession(): void {
  firstFetch = null;
}

export const resetServerConfigForTests = resetServerConfigSession;

export function useServerConfig(): ServerConfigState {
  const client = useApi();
  const config = useSession((s) => s.serverConfig);
  const tier = useSession((s) => s.tier);
  const [loading, setLoading] = useState(() => !useSession.getState().serverConfig);
  const [error, setError] = useState<ApiError | null>(null);
  const [fresh, setFresh] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const c = await client.getConfig();
      await kv.setJSON(KV_KEYS.serverConfig, c);
      useSession.getState().setServerConfig(c);
      setFresh(true);
      setError(null);
      return c;
    } catch (e) {
      const err = toApiError(e);
      setError(err);
      setFresh(false);
      // Unreachable → 'unknown' tier; any cached config stays for display-only (`state.cached`) rows.
      useSession.getState().setTier('unknown');
      return null;
    } finally {
      setLoading(false);
    }
  }, [client]);

  useEffect(() => {
    let cancelled = false;
    ensureServerConfig(client)
      .then((c) => {
        if (!cancelled) setFresh(Boolean(c));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client]);

  return { config, tier, loading, error, cached: Boolean(config) && !fresh, refresh };
}

/** Provides the client and kicks off the config load. Renders children immediately. */
export function ApiConfigProvider({ children, client }: { children: ReactNode; client?: ApiClient }) {
  const value = client ?? getClient();
  useEffect(() => {
    void ensureServerConfig(value);
  }, [value]);
  return createElement(ApiContext.Provider, { value }, children);
}
