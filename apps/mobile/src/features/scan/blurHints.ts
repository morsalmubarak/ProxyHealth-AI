// S5 "blurry hint" (web only, canvas variance): each picked photo is measured once on a small grey
// copy; blurry pages get `review.blur_hint` ("Page {n} looks blurry. Take it again?"). Native has
// no pixel access here, so the hook returns nothing there. Nothing is stored or sent.
// Once means once per page id for the life of the screen: on web every photo's session page is
// swapped to its JPEG on arrival (CL-104), so `pages` changes while measurements run; a running
// measurement is kept, not restarted (each start decodes the full-size original again).

import { useEffect, useRef, useState } from 'react';
import { Platform } from 'react-native';

import { looksBlurry, sharpnessScore } from '@/lib/image';
import type { CapturedPage } from '@/store/session';

import { webFileFor } from './pick';

/** Page numbers (1-based, document order) whose score says "blurry" (pure; exported for tests). */
export function blurryPageNumbers(pages: readonly CapturedPage[], scores: Readonly<Record<string, number | null>>): number[] {
  const out: number[] = [];
  pages.forEach((p, i) => {
    if (looksBlurry(scores[p.id] ?? null)) out.push(i + 1);
  });
  return out;
}

export function useBlurHints(pages: readonly CapturedPage[], enabled: boolean): number[] {
  const [scores, setScores] = useState<Record<string, number | null>>({});
  // Page ids already measured or being measured (see the header); results land until unmount.
  const asked = useRef(new Set<string>());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (Platform.OS !== 'web' || !enabled) return;
    for (const p of pages) {
      if (p.mimeType === 'application/pdf' || p.source === 'sample' || asked.current.has(p.id)) continue;
      asked.current.add(p.id);
      const file = webFileFor(p.id);
      void sharpnessScore(file ? { file } : { uri: p.uri })
        .catch(() => null)
        .then((score) => {
          if (mounted.current) setScores((s) => ({ ...s, [p.id]: score }));
        });
    }
  }, [pages, enabled]);
  return enabled ? blurryPageNumbers(pages, scores) : [];
}
