// S6 honest progress (CL-104): the step and tip timers start when the request is sent, not when
// "Read this paper" is tapped, so a slow compression of many photos never makes step 2 ("Reading")
// or the 20-second tip appear before the paper has even left the phone. A sample paper has nothing
// to prepare, so its steps start at once as before.

import { act, render } from '@testing-library/react-native';
import { useEffect } from 'react';
import { Text } from 'react-native';

import type { ApiClient } from '@/api/client';
import { setClient } from '@/api/config';
import { ApiError } from '@/api/errors';
import type { AnalyzeRequest } from '@/api/types';
import { type CapturedPage, useSession } from '@/store/session';

import { STEP_TIMES_MS, TIP_LONG_MS, useAnalyze } from './useAnalyze';

jest.mock('@react-native-async-storage/async-storage', () =>
  jest.requireActual('@react-native-async-storage/async-storage/jest/async-storage-mock'),
);

jest.mock('@/api/offline', () => ({ bundledFixture: () => ({ pages: 1 }), bundledFixtureResult: () => null }));

// Compression that finishes only when the test says so (12 phone photos on a slow phone).
let mockFinishCompressing: (() => void) | null = null;
jest.mock('@/features/scan/compress', () => {
  const actual = jest.requireActual('@/features/scan/compress');
  return {
    ...actual,
    compressPage: jest.fn(
      (page: { id: string }) =>
        new Promise((resolve) => {
          mockFinishCompressing = () =>
            resolve({ ...page, uri: 'data:image/jpeg;base64,SlBFRw==', base64: 'SlBFRw==', mimeType: 'image/jpeg', rotation: 0 });
        }),
    ),
  };
});

const sent: AnalyzeRequest[] = [];

/** An analyze call that is still reading (it only ends when aborted). */
const client = {
  analyze: jest.fn(
    (req: AnalyzeRequest, opts?: { signal?: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        sent.push(req);
        opts?.signal?.addEventListener('abort', () => reject(new ApiError({ code: 'timeout', status: 0 })));
      }),
  ),
} as unknown as ApiClient;

const PHOTO: CapturedPage = {
  id: 'p1',
  uri: 'file:///photo.jpg',
  mimeType: 'image/jpeg',
  width: 3000,
  height: 4000,
  rotation: 0,
  masks: [],
  source: 'camera',
};

function Probe() {
  const { start, status, step, tipKey } = useAnalyze();
  useEffect(() => {
    start();
  }, [start]);
  return <Text testID="progress">{`${status}|${step}|${tipKey ?? '-'}`}</Text>;
}

beforeEach(() => {
  sent.length = 0;
  mockFinishCompressing = null;
  useSession.getState().reset();
  setClient(client);
  jest.useFakeTimers();
});

afterEach(() => {
  jest.useRealTimers();
});

afterAll(() => setClient(null));

describe('reading progress timers', () => {
  it('a real scan: nothing advances while the pages are still being prepared', async () => {
    useSession.getState().setPages([PHOTO]);
    const screen = await render(<Probe />);
    const progress = () => screen.getByTestId('progress').props.children as string;
    expect(progress()).toBe('running|0|-');

    // 38 s of compressing: before CL-104 this showed step 3 and the 20-second tip.
    await act(async () => {
      jest.advanceTimersByTime(STEP_TIMES_MS[2] + TIP_LONG_MS);
    });
    expect(progress()).toBe('running|0|-');
    expect(sent).toHaveLength(0);

    await act(async () => {
      mockFinishCompressing?.();
    });
    expect(sent).toHaveLength(1);
    expect(progress()).toBe('running|0|-');

    await act(async () => {
      jest.advanceTimersByTime(STEP_TIMES_MS[1]);
    });
    expect(progress()).toBe('running|1|-');
    await act(async () => {
      jest.advanceTimersByTime(STEP_TIMES_MS[2] - STEP_TIMES_MS[1]);
    });
    expect(progress()).toBe('running|2|-');
    await act(async () => {
      jest.advanceTimersByTime(TIP_LONG_MS - STEP_TIMES_MS[2]);
    });
    expect(progress()).toBe('running|2|reading.tip_long');
    await screen.unmount();
  });

  it('a sample paper: the request goes out at once, so the steps start at once', async () => {
    useSession.getState().setDemoSampleId('medicaid_address_confirmation');
    const screen = await render(<Probe />);
    const progress = () => screen.getByTestId('progress').props.children as string;
    expect(sent).toHaveLength(1);
    await act(async () => {
      jest.advanceTimersByTime(STEP_TIMES_MS[1]);
    });
    expect(progress()).toBe('running|1|-');
    await screen.unmount();
  });
});
