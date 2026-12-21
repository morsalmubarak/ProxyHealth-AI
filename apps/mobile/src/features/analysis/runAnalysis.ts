// One analysis round trip (PRODUCT_SPEC S6, API_CONTRACT §3.5). Pure of React so it can be tested
// with a mocked client: prepare pages → build `AnalyzeRequest` → `client.analyze` (120 s timeout
// in the client) → result. Sample papers fall back to the bundled recorded result ONLY when the
// server cannot answer — unreachable, timed out, upstream unavailable or out of quota (D-29,
// CL-104) — never after the user's own Cancel; a real scan is never faked.

import type { ApiClient } from '@/api/client';
import { ApiError, fileUnreadableError, toApiError } from '@/api/errors';
import { bundledFixtureResult } from '@/api/offline';
import type { AnalysisResult, AnalyzeRequest, Platform as ClientPlatform } from '@/api/types';
import type { CapturedPage } from '@/store/session';

import { buildAnalyzeRequest, preparePages, type RequestContext } from './buildRequest';

export interface RunAnalysisInput {
  client: ApiClient;
  pages: CapturedPage[];
  ctx: RequestContext;
  signal?: AbortSignal;
  /** Called once the pages are prepared and the request is about to be sent (`useAnalyze` starts
   *  its progress timers here; tests observe the exact request). */
  onRequest?(req: AnalyzeRequest): void;
}

export interface RunAnalysisOutput {
  result: AnalysisResult;
  /** Pages as sent (compressed, masks burned on web); empty for sample papers. */
  displayPages: CapturedPage[];
  /** True when a bundled recorded sample result was used because the server could not answer
   *  (`SAMPLE_FALLBACK_CODES`). */
  offlineSample: boolean;
}

/** Errors after which a sample paper shows its bundled recorded result instead (CL-104). */
export const SAMPLE_FALLBACK_CODES: readonly string[] = ['network', 'timeout', 'upstream_unavailable', 'quota_exhausted'];

export function isAnalysisResult(value: unknown): value is AnalysisResult {
  return Boolean(value && typeof value === 'object' && 'analysis_id' in value && 'demands' in value);
}

const HEIC_MIMES: ReadonlySet<string> = new Set(['image/heic', 'image/heif']);

/** `preparePages` runs entirely on the device (decode, resize, burn masks). A failure there is a
 *  file problem, not a connection problem: keep any ApiError it raised (e.g. PDF too large) and
 *  turn everything else into `file_unreadable` so the user is not told "No internet". */
async function prepareOrExplain(pages: CapturedPage[], platform: ClientPlatform) {
  try {
    return await preparePages(pages, platform);
  } catch (e) {
    if (e instanceof ApiError) throw e;
    const heicOnWeb = platform === 'web' && pages.some((p) => HEIC_MIMES.has(p.mimeType));
    throw fileUnreadableError(e, { heicOnWeb });
  }
}

export async function runAnalysis({ client, pages, ctx, signal, onRequest }: RunAnalysisInput): Promise<RunAnalysisOutput> {
  const sample = ctx.demoSampleId;
  const prepared = sample
    ? { inputs: [], display: [] as CapturedPage[], masksAppliedClientSide: false }
    : await prepareOrExplain(pages, ctx.platform as ClientPlatform);
  if (signal?.aborted) throw new ApiError({ code: 'timeout', status: 0, message: 'aborted' });
  if (!sample && !prepared.inputs.length) {
    throw new ApiError({ code: 'invalid_request', status: 400, message: 'no pages' });
  }
  const req = buildAnalyzeRequest(prepared, ctx);
  onRequest?.(req);
  try {
    const result = await client.analyze(req, { signal });
    return { result, displayPages: prepared.display, offlineSample: false };
  } catch (e) {
    const err = toApiError(e);
    // The user's Cancel aborts with code 'timeout' too: that must stay a cancel, not a result.
    if (sample && !signal?.aborted && SAMPLE_FALLBACK_CODES.includes(err.code)) {
      const recorded = bundledFixtureResult(sample, ctx.targetLanguage);
      if (recorded && isAnalysisResult(recorded.result)) {
        return { result: { ...recorded.result, analysis_id: ctx.analysisId }, displayPages: [], offlineSample: true };
      }
    }
    throw err;
  }
}
