'use client';

/**
 * The consent screen of the API's OAuth server: Claude (or any MCP client the
 * person added) sends the browser here to ask for access to the shop *as this
 * person*.
 *
 * Signing in is the dashboard layout's job — it bounces an anonymous visitor to
 * /login with this whole URL as `next`, so password and passkey sign-in both
 * work unchanged. This page only shows who is asking and where the answer goes,
 * then relays the decision. The API re-validates the request on both calls; the
 * query string is never trusted because it passed through here.
 */

import { Suspense, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { ApiError, mcpApi, type McpAuthorizationParams, type McpAuthorizationPreview } from '@/lib/api';
import { Button, Spinner } from '@/components/ui';

const PARAM_NAMES = [
  'response_type',
  'client_id',
  'redirect_uri',
  'code_challenge',
  'code_challenge_method',
  'state',
  'scope',
  'resource',
] as const;

function readParams(search: URLSearchParams): McpAuthorizationParams {
  const out: Record<string, string> = {};
  for (const name of PARAM_NAMES) {
    const value = search.get(name);
    if (value !== null) out[name] = value;
  }
  return out as McpAuthorizationParams;
}

function ConsentScreen() {
  const search = useSearchParams();
  const params = useMemo(() => readParams(search), [search]);
  const [preview, setPreview] = useState<McpAuthorizationPreview | null>(null);
  const [error, setError] = useState('');
  const [allowWrite, setAllowWrite] = useState(false);
  const [deciding, setDeciding] = useState<'allow' | 'deny' | null>(null);

  useEffect(() => {
    let cancelled = false;
    mcpApi
      .preview(params)
      .then((p) => {
        if (cancelled) return;
        setPreview(p);
      })
      .catch((err) => {
        if (cancelled) return;
        // A request the API refuses (unknown client, redirect URI it never
        // registered, no PKCE) must not be bounced back to that redirect URI:
        // nothing about it is trustworthy, so the error stays on this page.
        setError(err instanceof ApiError ? err.message : 'This connection request could not be read.');
      });
    return () => {
      cancelled = true;
    };
  }, [params]);

  async function decide(approve: boolean) {
    setDeciding(approve ? 'allow' : 'deny');
    setError('');
    try {
      const { redirect_to } = await mcpApi.decide(params, approve, approve && allowWrite);
      window.location.assign(redirect_to);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not complete the request.');
      setDeciding(null);
    }
  }

  if (error && !preview) {
    return (
      <Panel>
        <h1 className="font-display text-2xl text-gray-800">Connection request refused</h1>
        <p role="alert" className="mt-3 text-sm text-gray-600 font-body">
          {error}
        </p>
        <p className="mt-3 text-xs text-gray-400 font-body">
          Start the connection again from Claude. If this keeps happening, the app asking for access may not be one
          this shop recognises.
        </p>
      </Panel>
    );
  }

  if (!preview) {
    return (
      <div className="flex justify-center py-20">
        <Spinner />
      </div>
    );
  }

  return (
    <Panel>
      <p className="text-[10px] uppercase tracking-widest text-gray-400 font-body">Connect an app</p>
      <h1 className="mt-1 font-display text-2xl text-gray-800 break-words">
        {preview.client_name} wants to act as you
      </h1>
      <p className="mt-3 text-sm text-gray-600 font-body">
        It will be able to use the admin console and the register&apos;s API as{' '}
        <span className="font-medium text-gray-800">{preview.user_email}</span>, with exactly the permissions your
        role has — nothing more. Everything it does is recorded in the audit log under your name.
      </p>

      <dl className="mt-5 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-xs font-body">
        <dt className="text-gray-400">App</dt>
        <dd className="text-gray-800 break-words">{preview.client_name}</dd>
        <dt className="text-gray-400">Sends access to</dt>
        <dd className="text-gray-800 break-all">{preview.redirect_host}</dd>
      </dl>

      <p className="mt-4 text-xs font-body text-gray-700">
        Approve only if you just clicked <span className="font-medium">Connect</span> in your own Claude. If a link
        someone sent you brought you here, deny it.
      </p>

      {preview.redirect_kind === 'this_computer' && (
        <div className="mt-4 border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-body text-amber-800">
          Access goes to a program on this computer, such as Claude Code. The name above was chosen by that program,
          so it proves nothing — allow it only if you started this connection from a program you trust.
        </div>
      )}
      {preview.redirect_kind === 'other' && (
        <div className="mt-4 border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-body text-amber-800">
          This app is not Claude. The name above was chosen by whoever registered it — check that you started this
          connection yourself and that you trust <span className="font-medium">{preview.redirect_host}</span> before
          allowing it.
        </div>
      )}

      {!preview.can_connect ? (
        <>
          <div role="alert" className="mt-5 border border-red-200 bg-red-50 px-3 py-2 text-xs font-body text-red-600">
            Your role does not include &ldquo;Connect Claude (MCP)&rdquo;. Ask an administrator to add it in Roles,
            then start the connection again.
          </div>
          {error && (
            <div
              role="alert"
              className="mt-4 border border-red-200 bg-red-50 px-3 py-2 text-xs font-body text-red-600"
            >
              {error}
            </div>
          )}
          <div className="mt-6 flex justify-end">
            <Button
              variant="secondary"
              disabled={deciding !== null}
              loading={deciding === 'deny'}
              onClick={() => decide(false)}
            >
              Back to {preview.client_name}
            </Button>
          </div>
        </>
      ) : (
        <>
          {/* Only offered when the app asked for it; the API grants write only
              then, whatever this page sends. Never pre-ticked. */}
          {preview.write_requested && (
            <label className="mt-5 flex items-start gap-3 border border-gray-200 px-3 py-3 cursor-pointer">
              <input
                type="checkbox"
                className="mt-0.5"
                checked={allowWrite}
                disabled={deciding !== null}
                onChange={(e) => setAllowWrite(e.target.checked)}
              />
              <span className="text-xs font-body text-gray-700">
                <span className="block font-medium text-gray-800">Allow changes</span>
                Create, edit and delete — orders, products, stock, prices, staff. Leave this off to let it read only.
              </span>
            </label>
          )}

          {error && (
            <div
              role="alert"
              className="mt-4 border border-red-200 bg-red-50 px-3 py-2 text-xs font-body text-red-600"
            >
              {error}
            </div>
          )}

          <div className="mt-6 flex justify-end gap-3">
            <Button
              variant="secondary"
              disabled={deciding !== null}
              loading={deciding === 'deny'}
              onClick={() => decide(false)}
            >
              Deny
            </Button>
            <Button disabled={deciding !== null} loading={deciding === 'allow'} onClick={() => decide(true)}>
              {allowWrite ? 'Allow read & write' : 'Allow read-only'}
            </Button>
          </div>
          <p className="mt-4 text-[11px] text-gray-400 font-body">
            You can disconnect it at any time under Security → Connected apps. Changing your password also
            disconnects it.
          </p>
        </>
      )}
    </Panel>
  );
}

function Panel({ children }: { children: React.ReactNode }) {
  return <div className="mx-auto mt-6 max-w-lg bg-white border border-gray-200 p-6">{children}</div>;
}

export default function McpAuthorizePage() {
  return (
    <Suspense
      fallback={
        <div className="flex justify-center py-20">
          <Spinner />
        </div>
      }
    >
      <ConsentScreen />
    </Suspense>
  );
}
