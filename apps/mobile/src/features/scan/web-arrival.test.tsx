// Web on-arrival work (CL-104, review finding 6): every picked photo is compressed on arrival and its
// session page swapped to the JPEG, so `pages` changes while S5's blur scores run. Each photo's
// sharpness is measured once (a page swap neither drops nor restarts a running measurement, each of
// which decodes the full-size original), and at most WEB_ARRIVAL_PARALLEL photos compress at once,
// however often the arrival pass runs again.

import { act, render } from '@testing-library/react-native';
import { Platform, Text } from 'react-native';

import { type CapturedPage, useSession } from '@/store/session';

import { forgetArrivalFailures, prepareArrivedPages, WEB_ARRIVAL_PARALLEL } from './arrival';
import { useBlurHints } from './blurHints';

jest.mock('@react-native-async-storage/async-storage', () =>
  jest.requireActual('@react-native-async-storage/async-storage/jest/async-storage-mock'),
);

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
}

function mockDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

const mockScores: Deferred<number | null>[] = [];
const mockEncodes: Deferred<{ base64: string; width: number; height: number; byteLength: number }>[] = [];

// Web has no canvas under Jest: the JPEG encoder and the blur score wait for the test to answer.
jest.mock('@/lib/image', () => {
  const actual = jest.requireActual('@/lib/image');
  return {
    ...actual,
    toJpegBase64: jest.fn(() => {
      const d = mockDeferred<{ base64: string; width: number; height: number; byteLength: number }>();
      mockEncodes.push(d);
      return d.promise;
    }),
    sharpnessScore: jest.fn(() => {
      const d = mockDeferred<number | null>();
      mockScores.push(d);
      return d.promise;
    }),
  };
});

const image = jest.requireMock('@/lib/image') as { toJpegBase64: jest.Mock; sharpnessScore: jest.Mock };

function webPhoto(id: string): CapturedPage {
  return { id, uri: `blob:http://localhost/${id}`, mimeType: 'image/png', width: 4000, height: 3000, rotation: 0, masks: [], source: 'library' };
}

const JPEG = { base64: 'SlBFRw==', width: 1600, height: 1200, byteLength: 4 };

async function flush(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

let os: typeof Platform.OS;

beforeEach(() => {
  os = Platform.OS;
  Platform.OS = 'web';
  mockScores.length = 0;
  mockEncodes.length = 0;
  image.toJpegBase64.mockClear();
  image.sharpnessScore.mockClear();
  forgetArrivalFailures();
  useSession.getState().setPages([]);
});

afterEach(() => {
  Platform.OS = os;
});

function Hints({ pages }: { pages: readonly CapturedPage[] }) {
  const blurry = useBlurHints(pages, true);
  return <Text testID="blurry">{blurry.join(',')}</Text>;
}

describe('S5 blur hints on web', () => {
  it('measures each photo once, even when its page is swapped to the JPEG mid-measurement', async () => {
    const pages = [webPhoto('a'), webPhoto('b'), webPhoto('c')];
    const screen = await render(<Hints pages={pages} />);
    expect(image.sharpnessScore).toHaveBeenCalledTimes(3);
    // The on-arrival compression swaps page a, then b, while all three measurements still run.
    const swapped = (p: CapturedPage): CapturedPage => ({ ...p, uri: 'data:image/jpeg;base64,SlBFRw==', mimeType: 'image/jpeg', base64: 'SlBFRw==' });
    let now = [swapped(pages[0]), pages[1], pages[2]];
    await screen.rerender(<Hints pages={now} />);
    now = [now[0], swapped(pages[1]), pages[2]];
    await screen.rerender(<Hints pages={now} />);
    expect(image.sharpnessScore).toHaveBeenCalledTimes(3); // not 3 + 2 + 1 restarts
    // The measurements started before the swaps still land.
    mockScores[0].resolve(10); // page 1 blurry
    mockScores[1].resolve(500);
    mockScores[2].resolve(12); // page 3 blurry
    await flush();
    expect(screen.getByTestId('blurry').props.children).toBe('1,3');
    // A page added later is measured once too.
    await screen.rerender(<Hints pages={[...now, webPhoto('d')]} />);
    expect(image.sharpnessScore).toHaveBeenCalledTimes(4);
    await screen.unmount();
    mockScores[3].resolve(1); // after unmount: ignored, no state update on an unmounted hook
    await flush();
  });

  it('skips PDFs and sample pages', async () => {
    const pdf: CapturedPage = { ...webPhoto('p'), mimeType: 'application/pdf', source: 'pdf' };
    const sample: CapturedPage = { ...webPhoto('s'), source: 'sample' };
    const screen = await render(<Hints pages={[pdf, sample]} />);
    expect(image.sharpnessScore).not.toHaveBeenCalled();
    await screen.unmount();
  });
});

describe('web compression on arrival', () => {
  it(`compresses at most ${WEB_ARRIVAL_PARALLEL} photos at once, each once, however often the pass reruns`, async () => {
    const pages = ['w1', 'w2', 'w3', 'w4', 'w5'].map(webPhoto);
    useSession.getState().setPages(pages);
    const passes = [prepareArrivedPages(useSession.getState().pages)];
    await flush();
    expect(image.toJpegBase64).toHaveBeenCalledTimes(WEB_ARRIVAL_PARALLEL);
    // Each finished swap changes `pages`, and the S5 hook runs the pass again.
    for (let done = 0; done < pages.length; done += 1) {
      passes.push(prepareArrivedPages(useSession.getState().pages));
      await flush();
      expect(mockEncodes.length).toBeLessThanOrEqual(done + WEB_ARRIVAL_PARALLEL);
      mockEncodes[done].resolve(JPEG);
      await flush();
    }
    await act(async () => {
      await Promise.all(passes);
    });
    expect(image.toJpegBase64).toHaveBeenCalledTimes(pages.length); // once per photo
    expect(useSession.getState().pages.every((p) => p.uri.startsWith('data:image/jpeg'))).toBe(true);
  });

  it('skips a queued photo that was removed while it waited', async () => {
    const pages = ['r1', 'r2', 'r3'].map(webPhoto);
    useSession.getState().setPages(pages);
    const pass = prepareArrivedPages(pages);
    await flush();
    expect(image.toJpegBase64).toHaveBeenCalledTimes(2);
    useSession.getState().removePage('r3'); // still queued
    mockEncodes[0].resolve(JPEG);
    mockEncodes[1].resolve(JPEG);
    await act(async () => {
      await pass;
    });
    expect(image.toJpegBase64).toHaveBeenCalledTimes(2);
  });
});
