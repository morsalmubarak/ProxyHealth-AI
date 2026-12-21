// Compress each new page as soon as it arrives (PRODUCT_SPEC S5 "compressing (per-page shimmer
// ≤ 1 s)"). Native: a camera shot or a picked photo / PDF lands in `Paths.cache/<Module>/`; S4 and
// S5 compress it right away (1600 px JPEG 0.8, `compress.ts`), which swaps the session's page to the
// compressed data and deletes the temp original — so "Your paper was not saved anywhere" is true
// from that moment, not only after the next cold start (the launch-time sweep stays as a backstop).
// Web (CL-104): picked photos stay in memory, but they are compressed on arrival too and the
// session's page is swapped to the JPEG, so "Read this paper" finds them ready instead of
// compressing every photo after the tap (≈ 1–4 s for 3 photos, more for 12). PDFs and sample pages
// are left alone there. Each web compression decodes a full-size photo in the tab, so at most
// `WEB_ARRIVAL_PARALLEL` run at once (12 × 12 MP at once is a memory spike on a phone's Safari);
// a page is queued once however often `pages` changes, and skipped if it was removed, turned or
// compressed ("Read this paper") while it waited.

import { useEffect, useMemo, useState } from 'react';
import { Platform } from 'react-native';

import { isCaptureTemp } from '@/lib/image';
import { type CapturedPage, useSession } from '@/store/session';

import { compressPage, isCompressed } from './compress';

/** Web: a picked or taken photo that is not a sample page (PDFs are sent as they are). */
export function isWebPhoto(page: CapturedPage): boolean {
  return page.source !== 'sample' && page.mimeType !== 'application/pdf';
}

/** Pages that still wait for compression (pure given `isTemp` / `web`; for tests): native temp
 *  originals, or web photos. */
export function pagesToPrepare(
  pages: readonly CapturedPage[],
  isTemp: (uri: string) => boolean = isCaptureTemp,
  web: boolean = Platform.OS === 'web',
): CapturedPage[] {
  return pages.filter((p) => (web ? isWebPhoto(p) : isTemp(p.uri)) && !isCompressed(p) && !failed.has(p.id));
}

/** Pages that could not be compressed are not retried on every render (the sweep removes them). */
const failed = new Set<string>();

export function forgetArrivalFailures(): void {
  failed.clear();
}

/** Web: compressions on arrival that run at once (see the header). Native runs them all. */
export const WEB_ARRIVAL_PARALLEL = 2;

let webRunning = 0;
const webWaiting: (() => void)[] = [];
/** Web: the queued or running arrival job of each page id. */
const webQueued = new Map<string, Promise<void>>();

function inWebSlot(job: () => Promise<void>): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    const start = () => {
      webRunning += 1;
      job()
        .then(resolve, reject)
        .finally(() => {
          webRunning -= 1;
          webWaiting.shift()?.();
        });
    };
    if (webRunning < WEB_ARRIVAL_PARALLEL) start();
    else webWaiting.push(start);
  });
}

function prepareOnWeb(page: CapturedPage): Promise<void> {
  const known = webQueued.get(page.id);
  if (known) return known;
  const job = inWebSlot(async () => {
    // The session's page as it is now: it may have been removed, turned or compressed meanwhile.
    const current = useSession.getState().pages.find((p) => p.id === page.id);
    if (!current || isCompressed(current)) return;
    await compressPage(current);
  }).finally(() => webQueued.delete(page.id));
  webQueued.set(page.id, job);
  return job;
}

/** Start compressing every waiting page; resolves when all of them settled. */
export function prepareArrivedPages(pages: readonly CapturedPage[], onSettled?: (id: string) => void): Promise<void> {
  const todo = pagesToPrepare(pages);
  const web = Platform.OS === 'web';
  return Promise.all(
    todo.map((p) =>
      (web ? prepareOnWeb(p) : compressPage(p).then(() => undefined))
        .catch(() => {
          failed.add(p.id);
        })
        .finally(() => onSettled?.(p.id)),
    ),
  ).then(() => undefined);
}

/** S4/S5 hook: compresses arriving pages (native temp files, web photos); returns the ids still
 *  being prepared. */
export function useCompressOnArrival(): ReadonlySet<string> {
  const pages = useSession((s) => s.pages);
  // Re-render when a page fails (it then stops counting as "being prepared").
  const [failures, setFailures] = useState(0);
  useEffect(() => {
    let alive = true;
    void prepareArrivedPages(pages).then(() => {
      if (alive) setFailures(failed.size);
    });
    return () => {
      alive = false;
    };
  }, [pages]);
  return useMemo(
    () => new Set(pagesToPrepare(pages).map((p) => p.id)),
    // `failures` changes when a page fails, so it stops counting as "being prepared".
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [pages, failures],
  );
}
