import React, { useCallback, useEffect, useState } from 'react';
import { T } from '../utils/theme';
import { Logo, Card, Btn, Input, CopyButton, LoadingScreen } from '../components/UI';
import { Icon } from '../components/Icon';
import { fmt, formatDateTime } from '../utils/helpers';
import { securePaymentsPublicAPI, type SecureBankDetails } from '../services/api';

// The unauthenticated, Clari5Pay-hosted payment page a PLAYER opens from a secure link. It is the
// only place bank details are ever shown, and only after the backend has bound this browser to the
// session and released them. The merchant never sees any of this. No bank detail is placed in the
// URL or browser storage — everything comes from per-request API responses and is held in memory.

type Phase = 'loading' | 'ready' | 'submitting' | 'done' | 'error';

// The link is /pay#<token>. A fragment is never sent to a server or in a Referer header, so the
// bearer token stays out of access logs. No path/query fallback is accepted: a URL that puts the
// token in the path has already leaked it to the Caddy/nginx access log before any JS runs, so we
// refuse to silently promote it. The player sees the invalid-link screen and must open a reissued
// /pay#<token> link instead.
const tokenFromHash = (): string => window.location.hash.replace(/^#\/?/, '').trim();

const MAX_PROOF_BYTES = 5 * 1024 * 1024;
const PROOF_ACCEPT = 'image/png,image/jpeg,image/webp,application/pdf';
// The same shape the server accepts.
const UTR_RE = /^[A-Za-z0-9][A-Za-z0-9/-]{5,63}$/;

const fileToDataUrl = (file: File): Promise<string> =>
  new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result));
    r.onerror = reject;
    r.readAsDataURL(file);
  });

const Row: React.FC<{ label: string; value: string; copy?: boolean }> = ({ label, value, copy }) => (
  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10,
    padding: '10px 0', borderBottom: `1px solid ${T.border}` }}>
    <span style={{ color: T.textMuted, fontSize: 13 }}>{label}</span>
    <span style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 700, textAlign: 'right' }}>
      {value}{copy && <CopyButton value={value} />}
    </span>
  </div>
);

const Shell: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div style={{ minHeight: '100vh', background: T.canvas, padding: '24px 16px',
    display: 'flex', flexDirection: 'column', alignItems: 'center' }}>
    <div style={{ width: '100%', maxWidth: 460 }}>
      <div style={{ display: 'flex', justifyContent: 'center', marginBottom: 18 }}><Logo size="md" /></div>
      {children}
      <p style={{ textAlign: 'center', color: T.textMuted, fontSize: 11, marginTop: 18, lineHeight: 1.5 }}>
        Secured by Clari5Pay. This page is bound to your device and expires shortly.<br />
        Device binding protects the link but does not by itself verify your identity.
      </p>
    </div>
  </div>
);

const Notice: React.FC<{ icon: string; title: string; message: string; tone?: 'error' | 'ok' }> =
  ({ icon, title, message, tone = 'error' }) => (
  <Card style={{ padding: 28, textAlign: 'center' }}>
    <div style={{ fontSize: 40, marginBottom: 10 }}>{icon}</div>
    <h2 style={{ fontSize: 18, marginBottom: 8, color: tone === 'ok' ? T.success : T.textMain }}>{title}</h2>
    <p style={{ color: T.textMuted, fontSize: 14, lineHeight: 1.6 }}>{message}</p>
  </Card>
);

const PaymentSession: React.FC<{ token: string }> = ({ token }) => {
  const [phase, setPhase] = useState<Phase>('loading');
  const [error, setError] = useState<{ title: string; message: string }>({ title: '', message: '' });
  const [details, setDetails] = useState<SecureBankDetails | null>(null);
  const [opening, setOpening] = useState<{ n: number; max: number } | null>(null);
  const [utr, setUtr] = useState('');
  const [proof, setProof] = useState<string>('');
  const [proofName, setProofName] = useState('');
  const [fileErr, setFileErr] = useState('');
  const [submitErr, setSubmitErr] = useState('');

  const fail = (title: string, message: string) => { setError({ title, message }); setPhase('error'); };

  const open = useCallback(async () => {
    if (!token) { fail('Invalid link', 'This payment link is missing or malformed.'); return; }
    try {
      const v = await securePaymentsPublicAPI.validate(token);
      if (v.proofSubmitted) { fail('Already submitted', 'Payment proof has already been submitted for this link.'); return; }
      if (v.status !== 'ACTIVE') {
        const msg: Record<string, string> = {
          EXPIRED: 'This payment link has expired.',
          REVOKED: 'This payment link has been revoked.',
          COMPLETED: 'This deposit has already been completed.',
          REJECTED: 'This deposit was rejected.',
        };
        fail('Link unavailable', msg[v.status] || 'This payment link is no longer available.');
        return;
      }
      const act = await securePaymentsPublicAPI.activate(token);
      setOpening({ n: act.openingNumber, max: act.maxOpenings });
      const det = await securePaymentsPublicAPI.details(token);
      setDetails(det);
      setPhase('ready');
    } catch (e: any) {
      const code = e?.response?.status;
      const detail = e?.response?.data?.detail;
      if (code === 429) fail('Opening limit reached', detail || 'This link has reached its maximum number of openings.');
      else if (code === 403) fail('Opened on another device', detail || 'This link was opened on another device and can only be continued there.');
      else if (code === 404) fail('Invalid link', 'This payment link is invalid.');
      else fail('Unavailable', detail || 'This payment link is not available right now.');
    }
  }, [token]);

  useEffect(() => { open(); }, [open]);

  const pickFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    setFileErr('');
    const f = e.target.files?.[0];
    if (!f) return;
    if (f.size > MAX_PROOF_BYTES) { setFileErr('File is too large. Maximum size is 5 MB.'); return; }
    if (!/^image\/(png|jpe?g|webp)$|^application\/pdf$/.test(f.type)) {
      setFileErr('Allowed: JPG, JPEG, PNG, WEBP, PDF.'); return;
    }
    setProof(await fileToDataUrl(f));
    setProofName(f.name);
  };

  const submit = async () => {
    setSubmitErr('');
    if (!utr.trim()) { setSubmitErr('Enter the UTR / reference number from your payment.'); return; }
    if (!UTR_RE.test(utr.trim())) { setSubmitErr('A UTR is 6 to 64 letters, digits, "/" or "-", with no spaces.'); return; }
    if (!proof) { setSubmitErr('Attach a screenshot of your payment.'); return; }
    if (!details?.csrfToken) { setSubmitErr('Please reload the page and try again.'); return; }
    setPhase('submitting');
    try {
      await securePaymentsPublicAPI.submitProof(token, details.csrfToken, utr.trim(), [proof]);
      setPhase('done');
    } catch (e: any) {
      setSubmitErr(e?.response?.data?.detail || 'Could not submit. Please try again.');
      setPhase('ready');
    }
  };

  if (phase === 'loading') return <Shell><LoadingScreen label="Preparing your secure payment page…" /></Shell>;
  if (phase === 'error') return <Shell><Notice icon="⚠️" title={error.title} message={error.message} /></Shell>;
  if (phase === 'done') return (
    <Shell><Notice icon="✅" tone="ok" title="Payment submitted"
      message="Thank you. Your payment details are with Clari5Pay for verification. You can close this page." /></Shell>
  );

  return (
    <Shell>
      <Card style={{ padding: 22 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
          <h2 style={{ fontSize: 17 }}>Complete your deposit</h2>
          {opening && <span style={{ fontSize: 11, color: T.textMuted }}>Opening {opening.n}/{opening.max}</span>}
        </div>
        <p style={{ color: T.textMuted, fontSize: 13, marginBottom: 14 }}>
          Pay the exact amount using the details below, then enter your UTR and upload a screenshot.
        </p>

        {details && (
          <div style={{ background: T.canvas, borderRadius: 10, padding: '4px 14px', marginBottom: 16 }}>
            <Row label="Reference" value={details.ref} />
            <Row label="Amount" value={fmt(details.amount)} copy />
            {details.paymentMethod && <Row label="Payment Method" value={details.paymentMethod} />}
            {details.upiId && <Row label="UPI ID" value={details.upiId} copy />}
            {details.accountName && <Row label="Account Name" value={details.accountName} />}
            {details.bankName && <Row label="Bank" value={details.bankName} />}
            {details.accountNumber && <Row label="Account Number" value={details.accountNumber} copy />}
            {details.ifsc && <Row label="IFSC" value={details.ifsc} copy />}
            {details.branch && <Row label="Branch" value={details.branch} />}
          </div>
        )}

        {details && (
          <ol style={{ color: T.textMuted, fontSize: 12.5, lineHeight: 1.7, margin: '0 0 16px', paddingLeft: 18, listStyle: 'decimal' }}>
            <li>Send exactly {fmt(details.amount)}{details.upiId ? ' to the UPI ID or bank account above' : ' to the bank account above'}.</li>
            <li>Copy the UTR / transaction reference shown by your bank or UPI app.</li>
            <li>Enter it below with a screenshot of the successful payment.</li>
            {details.expiresAt && <li>Finish before {formatDateTime(details.expiresAt)}; the link expires then.</li>}
          </ol>
        )}

        <label style={{ fontSize: 13, fontWeight: 600 }}>UTR / Reference number</label>
        <Input value={utr} onChange={(e) => setUtr(e.target.value)} placeholder="e.g. 1234567890" style={{ marginTop: 6, marginBottom: 14 }} />

        <label style={{ fontSize: 13, fontWeight: 600 }}>Payment screenshot</label>
        <div style={{ marginTop: 6 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer',
            border: `1px dashed ${T.border}`, borderRadius: 10, padding: '12px 14px', color: T.textMuted }}>
            <Icon name="upload" size={16} />
            <span style={{ fontSize: 13 }}>{proofName || 'Choose an image or PDF (max 5 MB)'}</span>
            <input type="file" accept={PROOF_ACCEPT} onChange={pickFile} style={{ display: 'none' }} />
          </label>
        </div>
        {fileErr && <p style={{ color: T.danger, fontSize: 12, marginTop: 6 }}>{fileErr}</p>}
        {submitErr && <p style={{ color: T.danger, fontSize: 12, marginTop: 10 }}>{submitErr}</p>}

        <Btn onClick={submit} disabled={phase === 'submitting'} style={{ width: '100%', marginTop: 16 }}>
          {phase === 'submitting' ? 'Submitting…' : 'Submit Payment'}
        </Btn>
      </Card>
    </Shell>
  );
};

// Opening a different link in the same tab changes only the fragment, which does not reload the
// page, so the session is remounted for the new token.
const PlayerPaymentPage: React.FC = () => {
  const [token, setToken] = useState(tokenFromHash);
  useEffect(() => {
    const onChange = () => setToken(tokenFromHash());
    window.addEventListener('hashchange', onChange);
    return () => window.removeEventListener('hashchange', onChange);
  }, []);
  return <PaymentSession key={token} token={token} />;
};

export default PlayerPaymentPage;
