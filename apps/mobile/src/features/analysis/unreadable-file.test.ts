// A page that cannot be opened on the device (an iPhone HEIC photo in a browser without HEIC
// support, a photo still in the cloud, a damaged file) used to surface as `err.network` —
// "No internet … Nothing was sent." — although the connection was fine. These tests pin the
// fix: local preparation failures become `file_unreadable`, never an offline error.

import type { ApiClient } from '@/api/client';
import { ApiError, toApiError } from '@/api/errors';
import { primaryErrorAction } from '@/design/components/States';
import type { CapturedPage } from '@/store/session';

import type { RequestContext } from './buildRequest';
import { runAnalysis } from './runAnalysis';

jest.mock('@react-native-async-storage/async-storage', () =>
  jest.requireActual('@react-native-async-storage/async-storage/jest/async-storage-mock'),
);

jest.mock('@/lib/image', () => {
  const actual = jest.requireActual('@/lib/image');
  return {
    ...actual,
    toJpegBase64: jest.fn(async () => {
      throw new Error('image_decode_failed');
    }),
    burnMasksOnCanvas: jest.fn(async () => 'QlVSTkVE'),
  };
});

jest.mock('@/lib/pdf', () => {
  const actual = jest.requireActual('@/lib/pdf');
  return { ...actual, readPdfBase64: jest.fn(async () => ({ base64: 'JVBERi0=', byteLength: 5 })) };
});

jest.mock('@/api/offline', () => ({ bundledFixtureResult: () => null }));

const image = jest.requireMock('@/lib/image') as { toJpegBase64: jest.Mock };
const pdf = jest.requireMock('@/lib/pdf') as { readPdfBase64: jest.Mock };

function page(patch: Partial<CapturedPage> = {}): CapturedPage {
  return { id: 'page_1', uri: 'blob:p1', mimeType: 'image/jpeg', rotation: 0, masks: [], source: 'library', ...patch };
}

function ctx(patch: Partial<RequestContext> = {}): RequestContext {
  return {
    targetLanguage: 'en',
    uiDirection: 'ltr',
    platform: 'web',
    analysisId: 'a3f1c9e2-7b4d-4e0a-9c2b-5d6e7f8a9b0c',
    demoSampleId: null,
    state: 'VA',
    zip3: '223',
    hideIdNumbers: false,
    preferences: { tone: 'plain', calendarNotes: [], dateFormat: 'auto' },
    ...patch,
  };
}

function client(): { client: ApiClient; analyze: jest.Mock } {
  const analyze = jest.fn();
  return { client: { analyze } as unknown as ApiClient, analyze };
}

async function failure(pages: CapturedPage[], c: RequestContext): Promise<ApiError> {
  const { client: cl, analyze } = client();
  const err = await runAnalysis({ client: cl, pages, ctx: c }).then(
    () => {
      throw new Error('expected runAnalysis to reject');
    },
    (e: unknown) => e,
  );
  expect(analyze).not.toHaveBeenCalled(); // nothing left the device
  expect(err).toBeInstanceOf(ApiError);
  return err as ApiError;
}

describe('unreadable pages are a file problem, not "No internet"', () => {
  beforeEach(() => jest.clearAllMocks());

  it('a photo the browser cannot decode becomes file_unreadable', async () => {
    const err = await failure([page()], ctx());
    expect(err.code).toBe('file_unreadable');
    expect(err.isOffline()).toBe(false);
    expect(err.userMessageKey).toBe('err.file_unreadable');
    // ...and stays that way when the hook wraps it again.
    expect(toApiError(err)).toBe(err);
  });

  it('a HEIC page on web gets the HEIC-specific copy', async () => {
    const err = await failure([page({ mimeType: 'image/heic', uri: 'blob:IMG_0001.HEIC' })], ctx());
    expect(err.code).toBe('file_unreadable');
    expect(err.userMessageKey).toBe('err.heic_unsupported');
  });

  it('HEIC on a phone app keeps the general copy (native decodes HEIC; the cause is elsewhere)', async () => {
    const err = await failure([page({ mimeType: 'image/heic', uri: 'file:///x.heic' })], ctx({ platform: 'ios' }));
    expect(err.userMessageKey).toBe('err.file_unreadable');
  });

  it('a PDF that cannot be read also becomes file_unreadable', async () => {
    pdf.readPdfBase64.mockRejectedValueOnce(new Error('read_failed'));
    const err = await failure([page({ mimeType: 'application/pdf', source: 'pdf', uri: 'blob:x' })], ctx());
    expect(err.code).toBe('file_unreadable');
  });

  it('an ApiError raised while preparing (e.g. PDF too large) is passed through unchanged', async () => {
    const tooBig = new ApiError({ code: 'payload_too_large', status: 413 });
    pdf.readPdfBase64.mockRejectedValueOnce(tooBig);
    const err = await failure([page({ mimeType: 'application/pdf', source: 'pdf', uri: 'blob:x' })], ctx());
    expect(err).toBe(tooBig);
  });

  it('offers no Retry for file_unreadable (the same file would fail again)', () => {
    expect(primaryErrorAction(new ApiError({ code: 'file_unreadable', status: 0 }))).toBe('none');
  });

  it('a real transport failure is still reported as network', async () => {
    image.toJpegBase64.mockResolvedValueOnce({ base64: 'SlBFRw==', width: 10, height: 10, byteLength: 4 });
    const { client: cl } = client();
    (cl.analyze as jest.Mock).mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await expect(runAnalysis({ client: cl, pages: [page()], ctx: ctx() })).rejects.toMatchObject({ code: 'network' });
  });
});

describe('copy', () => {
  const en = jest.requireActual('@/i18n/packs/en.json') as Record<string, string>;
  it('both new keys exist and never say "No internet"', () => {
    for (const k of ['err.file_unreadable', 'err.heic_unsupported']) {
      expect(typeof en[k]).toBe('string');
      expect(en[k]).not.toMatch(/internet|connection/i);
      expect(en[k]).toMatch(/Nothing was sent/);
    }
  });
});
