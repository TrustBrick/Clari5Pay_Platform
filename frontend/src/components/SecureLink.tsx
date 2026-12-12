import React, { useState } from 'react';
import { T } from '../utils/theme';
import { Btn, CopyButton, Input } from './UI';
import { Icon } from './Icon';
import { fmt, formatDateTime, secureStatusInfo, shownSecureStatus } from '../utils/helpers';
import type { SecureLinkRecord } from '../services/api';
import type { Transaction } from '../types';

// Secure Payment Link pieces shown inside the ORDINARY deposit screens. A merchant only ever holds
// the shareable URL and the status: no receiving account, UTR or proof reaches them because the API
// never sends those. The Admin panel below is fed by an Admin-only endpoint.

/** Copy and Share for a usable link. Share uses the device's share sheet and falls back to copy. */
export const SecureLinkActions: React.FC<{ link: string }> = ({ link }) => {
  const [copied, setCopied] = useState(false);
  const share = async (e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      if (navigator.share) { await navigator.share({ title: 'Clari5Pay secure payment', url: link }); return; }
    } catch (err: any) {
      if (err?.name === 'AbortError') return;   // the user closed the share sheet
    }
    try { await navigator.clipboard.writeText(link); setCopied(true); setTimeout(() => setCopied(false), 1200); }
    catch { /* clipboard blocked */ }
  };
  return (
    <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center', whiteSpace: 'nowrap' }}>
      <CopyButton value={link} label="Copy Link" stop />
      <Btn size="sm" variant="ghost" onClick={share as any}>
        <Icon name={copied ? 'approve' : 'share'} size={14} /> {copied ? 'Copied' : 'Share Link'}
      </Btn>
    </span>
  );
};

export const SecureStatusChip: React.FC<{ status: string }> = ({ status }) => {
  const s = secureStatusInfo(status);
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4, padding: '2px 8px', borderRadius: 6,
      fontSize: 10.5, fontWeight: 700, color: s.color, background: s.bg, whiteSpace: 'nowrap' }}>
      <Icon name="link" size={11} /> {s.label}
    </span>
  );
};

const Line: React.FC<{ k: string; v: React.ReactNode }> = ({ k, v }) => (
  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, padding: '6px 0',
    borderBottom: `1px solid ${T.borderLight}`, fontSize: 12.5 }}>
    <span style={{ color: T.textMuted }}>{k}</span>
    <span style={{ color: T.textMain, fontWeight: 700, textAlign: 'right', wordBreak: 'break-word' }}>{v}</span>
  </div>
);

const Heading: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <p style={{ fontSize: 11, fontWeight: 800, color: T.textMuted, textTransform: 'uppercase',
    letterSpacing: '0.05em', margin: '0 0 8px' }}>{children}</p>
);

/** The merchant's view inside Transaction Details: status, expiry and the link — nothing else. */
export const SecureLinkSection: React.FC<{ tx: Transaction }> = ({ tx }) => {
  const status = shownSecureStatus(tx);
  if (!tx.secureDelivery) return null;
  return (
    <div style={{ marginBottom: 16 }}>
      <Heading>Secure Payment Link</Heading>
      <div style={{ background: T.canvas, borderRadius: 10, padding: '8px 14px 12px' }}>
        {status && <Line k="Link Status" v={<SecureStatusChip status={status} />} />}
        {status === 'ACTIVE' && tx.secureExpiresAt && <Line k="Expires" v={formatDateTime(tx.secureExpiresAt)} />}
        {tx.secureLink && <div style={{ marginTop: 10 }}><SecureLinkActions link={tx.secureLink} /></div>}
        <p style={{ fontSize: 11.5, color: T.textMuted, margin: '8px 0 0', lineHeight: 1.5 }}>
          Payment details are shown to the player on Clari5Pay's secure page only. The player submits
          their payment proof there.
          {status === 'EXPIRED' || status === 'REVOKED' || status === 'NO_LINK'
            ? ' A new link appears here once Clari5Pay issues one.' : ''}
        </p>
      </div>
    </div>
  );
};

/** The Admin's record of a secure deposit on the normal transaction screen. */
export const AdminSecureLinkPanel: React.FC<{
  record: SecureLinkRecord;
  canAct: boolean;
  busy: boolean;
  onRevoke: (reason: string) => void;
  onReissue?: () => void;
  /** The screen's ordinary proof viewer, so player screenshots open like any other slip. */
  renderProofs: (urls: string[]) => React.ReactNode;
}> = ({ record, canAct, busy, onRevoke, onReissue, renderProofs }) => {
  const [revoking, setRevoking] = useState(false);
  const [reason, setReason] = useState('');
  const s = record.session;
  const bank = s?.bankDetails || {};
  return (
    <div style={{ marginTop: 18, paddingTop: 16, borderTop: `1px solid ${T.border}` }}>
      <Heading>Secure Payment Link</Heading>
      <div style={{ background: T.canvas, borderRadius: 10, padding: '8px 14px 12px' }}>
        {record.status && <Line k="Link Status" v={<SecureStatusChip status={record.status} />} />}
        {record.status === 'NO_LINK' && (
          <p style={{ fontSize: 12, color: T.danger, margin: '8px 0 0', fontWeight: 700, lineHeight: 1.5 }}>
            No secure link could be generated. The merchant has not been given any account details.
            Fix the cause, then assign an account or run the allocation again.
          </p>
        )}
        {s && (
          <>
            {s.ref && <Line k="Deposit Reference" v={s.ref} />}
            {s.merchantName && <Line k="Merchant" v={s.merchantName} />}
            <Line k="Deposit Amount" v={fmt(s.amount)} />
            {s.paymentMethod && <Line k="Payment Method" v={s.paymentMethod} />}
            {s.accountRef && (
              <Line k="Receiving Account" v={[s.accountRef, bank.bankName, bank.accountName,
                bank.accountNumber, bank.ifsc, bank.upiId].filter(Boolean).join(' · ')} />
            )}
            <Line k="Openings" v={`${s.openingCount} of ${s.maxOpenings}`} />
            {s.expiresAt && <Line k="Expires" v={formatDateTime(s.expiresAt)} />}
            {s.revokedAt && <Line k="Revoked" v={[formatDateTime(s.revokedAt), s.revokedBy, s.revokeReason].filter(Boolean).join(' · ')} />}
            {s.proofSubmittedAt && <Line k="Submitted At" v={formatDateTime(s.proofSubmittedAt)} />}
            {record.status === 'PROOF_SUBMITTED' && <Line k="Verification" v="Pending verification" />}
            {s.verifiedAt && <Line k="Decision" v={[formatDateTime(s.verifiedAt), s.verifiedBy, s.verifyRemark].filter(Boolean).join(' · ')} />}
          </>
        )}
        {record.link && <div style={{ marginTop: 10 }}><SecureLinkActions link={record.link} /></div>}
      </div>

      {s?.utr && (
        <div style={{ marginTop: 12 }}>
          <Heading>Player Payment Proof</Heading>
          <div style={{ background: T.canvas, borderRadius: 10, padding: '8px 14px 12px' }}>
            <Line k="Player UTR" v={<span>{s.utr} <CopyButton value={s.utr} /></span>} />
            <div style={{ marginTop: 10 }}>
              {(s.proofs || []).length
                ? renderProofs(s.proofs || [])
                : <span style={{ fontSize: 12, color: T.danger }}>No proof file is available.</span>}
            </div>
          </div>
        </div>
      )}

      {record.reissueNote && !record.canReissue && (
        <p style={{ fontSize: 11.5, color: T.textMuted, margin: '10px 0 0', lineHeight: 1.5, fontStyle: 'italic' }}>
          {record.reissueNote}
        </p>
      )}

      {canAct && (record.canRevoke || (record.canReissue && onReissue)) && (
        <div style={{ marginTop: 12 }}>
          {!revoking ? (
            <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
              {record.canReissue && onReissue && (
                <Btn size="sm" onClick={onReissue} disabled={busy}><Icon name="refresh" size={13} /> Reissue Link</Btn>
              )}
              {record.canRevoke && (
                <Btn size="sm" variant="danger" onClick={() => setRevoking(true)} disabled={busy}>Revoke Link</Btn>
              )}
            </div>
          ) : (
            <div>
              <Input label="Revocation Reason" value={reason} onChange={e => setReason(e.target.value)}
                placeholder="Optional — recorded in the audit trail" />
              <div style={{ display: 'flex', gap: 10 }}>
                <Btn size="sm" variant="danger" disabled={busy}
                  onClick={() => { onRevoke(reason.trim()); setRevoking(false); setReason(''); }}>Confirm Revoke</Btn>
                <Btn size="sm" variant="ghost" onClick={() => setRevoking(false)}>Cancel</Btn>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
