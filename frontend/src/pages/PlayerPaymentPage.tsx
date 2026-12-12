import React, { useCallback, useEffect, useRef, useState } from 'react';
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

// FastAPI/Caddy/axios can all return `detail` as something other than a string (a validation error
// is a LIST OF OBJECTS). Rendering one as a React child throws and, with no boundary, unmounts the
// whole tree — the blank page a player saw on Android. Every server/network message goes through
// here so only a plain sentence can ever reach the DOM.
const safeMessage = (e: any, fallback: string): string => {
  const status = e?.response?.status;
  const d = e?.response?.data?.detail;
  if (typeof d === 'string' && d.trim()) return d;
  if (status === 413) return 'The screenshot is too large. Choose a smaller image (under 5 MB) and try again.';
  if (status === 429) return 'Too many attempts. Please wait a moment and try again.';
  if (status >= 500) return 'Clari5Pay is busy right now. Your payment was not lost — please try again in a moment.';
  if (e?.code === 'ECONNABORTED') return 'The upload took too long. Check your connection and try again.';
  if (!e?.response) return 'Network problem — check your connection and try again.';
  return fallback;
};

// Android pickers sometimes hand back a file with an empty MIME type; fall back to the extension.
const mimeOf = (f: File): string => {
  if (f.type) return f.type.toLowerCase();
  const ext = f.name.split('.').pop()?.toLowerCase();
  return ({ jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', webp: 'image/webp', pdf: 'application/pdf' } as Record<string, string>)[ext || ''] || '';
};

// Phone-camera photos are routinely 4–12 MB. Shrink an image to at most 2000 px / JPEG 0.85 so it
// fits the 5 MB limit and uploads quickly on mobile data. Any failure returns the original file.
const shrinkImage = async (f: File): Promise<File> => {
  try {
    if (!/^image\/(jpeg|png|webp)$/.test(mimeOf(f)) || f.size < 1.5 * 1024 * 1024) return f;
    const url = URL.createObjectURL(f);
    const img = await new Promise<HTMLImageElement>((res, rej) => {
      const i = new Image(); i.onload = () => res(i); i.onerror = rej; i.src = url;
    });
    URL.revokeObjectURL(url);
    const scale = Math.min(1, 2000 / Math.max(img.naturalWidth, img.naturalHeight));
    const c = document.createElement('canvas');
    c.width = Math.max(1, Math.round(img.naturalWidth * scale));
    c.height = Math.max(1, Math.round(img.naturalHeight * scale));
    const ctx = c.getContext('2d');
    if (!ctx) return f;
    ctx.drawImage(img, 0, 0, c.width, c.height);
    const blob: Blob | null = await new Promise(r => c.toBlob(r, 'image/jpeg', 0.85));
    if (!blob || blob.size >= f.size) return f;
    return new File([blob], f.name.replace(/\.\w+$/, '') + '.jpg', { type: 'image/jpeg' });
  } catch { return f; }
};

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
  const inFlight = useRef(false);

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
      const detail = typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : undefined;
      if (code === 429) fail('Opening limit reached', detail || 'This link has reached its maximum number of openings.');
      else if (code === 403) fail('Opened on another device', detail || 'This link was opened on another device and can only be continued there.');
      else if (code === 404) fail('Invalid link', 'This payment link is invalid.');
      else fail('Unavailable', detail || 'This payment link is not available right now.');
    }
  }, [token]);

  useEffect(() => { open(); }, [open]);

  const pickFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    setFileErr('');
    const input = e.target;
    let f = input.files?.[0];
    if (!f) return;
    try {
      const type = mimeOf(f);
      if (!/^image\/(png|jpe?g|webp)$|^application\/pdf$/.test(type)) {
        setProof(''); setProofName(''); setFileErr('Allowed: JPG, JPEG, PNG, WEBP, PDF.'); return;
      }
      f = await shrinkImage(f);
      if (f.size > MAX_PROOF_BYTES) { setProof(''); setProofName(''); setFileErr('File is too large. Maximum size is 5 MB.'); return; }
      const dataUrl = await fileToDataUrl(f);
      // Some Android pickers produce "data:application/octet-stream;base64,…" for a typed file.
      const fixed = dataUrl.startsWith('data:application/octet-stream') || dataUrl.startsWith('data:;')
        ? dataUrl.replace(/^data:[^;,]*/, `data:${mimeOf(f) || 'image/jpeg'}`) : dataUrl;
      setProof(fixed);
      setProofName(f.name);
    } catch {
      setProof(''); setProofName('');
      setFileErr('Could not read that file. Please choose it again or pick a different one.');
    } finally {
      input.value = '';   // choosing the same file again must still fire onChange
    }
  };

  const submit = async () => {
    if (inFlight.current) return;                       // a double tap must not send twice
    setSubmitErr('');
    if (!utr.trim()) { setSubmitErr('Enter the UTR / reference number from your payment.'); return; }
    if (!UTR_RE.test(utr.trim())) { setSubmitErr('A UTR is 6 to 64 letters, digits, "/" or "-", with no spaces.'); return; }
    if (!proof) { setSubmitErr('Attach a screenshot of your payment.'); return; }
    if (!details?.csrfToken) { setSubmitErr('Please reload the page and try again.'); return; }
    inFlight.current = true;
    setPhase('submitting');
    try {
      await securePaymentsPublicAPI.submitProof(token, details.csrfToken, utr.trim(), [proof]);
      setPhase('done');
    } catch (e: any) {
      // 409 means the first attempt already reached the server (e.g. a retry after a dropped
      // response): the submission exists, so show success rather than inviting a second one.
      if (e?.response?.status === 409 && /already been submitted/i.test(String(e?.response?.data?.detail || ''))) {
        setPhase('done');
      } else {
        setSubmitErr(safeMessage(e, 'Could not submit. Please try again.'));
        setPhase('ready');
      }
    } finally {
      inFlight.current = false;
    }
  };

  if (phase === 'loading') return <Shell><LoadingScreen label="Preparing your secure payment page…" /></Shell>;
  if (phase === 'error') return <Shell><Notice icon="⚠️" title={error.title} message={error.message} /></Shell>;
  if (phase === 'done') return (
    <Shell><Notice icon="✅" tone="ok" title="Payment submitted successfully"
      message="Payment submitted successfully. Your payment is awaiting verification. You can close this page." /></Shell>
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
            <li>Send exactly {fmt(details.amount)}{details.upiId ? ' to the UPI ID above' : ' to the bank account above'}.</li>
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

// A render error anywhere below must never leave the player on a blank white page.
class PageBoundary extends React.Component<{ children: React.ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch(err: unknown) { console.error('payment page error', err); }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <Shell>
        <Notice icon="⚠️" title="Something went wrong"
          message="This page could not be displayed. Please reload it. If you have already submitted your payment, you do not need to submit it again." />
        <div style={{ marginTop: 14 }}><Btn onClick={() => window.location.reload()} style={{ width: '100%' }}>Reload page</Btn></div>
      </Shell>
    );
  }
}

// Opening a different link in the same tab changes only the fragment, which does not reload the
// page, so the session is remounted for the new token.
const PlayerPaymentPage: React.FC = () => {
  const [token, setToken] = useState(tokenFromHash);
  useEffect(() => {
    const onChange = () => setToken(tokenFromHash());
    window.addEventListener('hashchange', onChange);
    return () => window.removeEventListener('hashchange', onChange);
  }, []);
  return <PageBoundary key={token}><PaymentSession token={token} /></PageBoundary>;
};

export default PlayerPaymentPage;
