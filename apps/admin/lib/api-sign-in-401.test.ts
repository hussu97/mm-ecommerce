import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, authApi, isSignInPath } from './api';

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('sign-in 401s', () => {
  it('names only the sign-in calls', () => {
    expect(isSignInPath('/auth/login')).toBe(true);
    expect(isSignInPath('/auth/admin/passkeys/login/verify')).toBe(true);
    expect(isSignInPath('/auth/me')).toBe(false);
    expect(isSignInPath('/orders')).toBe(false);
  });

  it('shows the wrong-password message instead of "Session expired"', async () => {
    const fetchMock = vi.fn(async () => json(401, { detail: 'Invalid email or password' }));
    vi.stubGlobal('fetch', fetchMock);

    const err = await authApi.login('someone@example.com', 'wrong').catch(e => e);

    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(401);
    expect(err.message).toBe('Invalid email or password');
    // No refresh attempt: the one call made is the login itself.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toContain('/auth/login');
  });

  it('still refreshes and retries an ordinary 401', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(json(200, {}))
      .mockResolvedValueOnce(json(200, { id: 'u1' }));
    vi.stubGlobal('fetch', fetchMock);

    await expect(authApi.me()).resolves.toEqual({ id: 'u1' });
    expect(String(fetchMock.mock.calls[1][0])).toContain('/auth/refresh');
  });
});
