import React from 'react';
import { T } from '../utils/theme';
import { fmt, typeLabel, depositTypeLabel, memberLabel, isCryptoTx, isCardDeposit, formatIstParts, shownSecureStatus } from '../utils/helpers';
import { SecureLinkActions, SecureStatusChip } from './SecureLink';
import { Badge, Btn, TableSkeleton, CopyButton } from './UI';
import { Icon, type IconName } from './Icon';
import type { Transaction } from '../types';

type ActionMode = 'admin' | 'merchant' | 'view' | 'none';

interface TxTableProps {
  txns: Transaction[];
  onAction?: (t: Transaction, action: string) => void;
  actionMode?: ActionMode;
  viewerRole?: string;
  loading?: boolean;
  /** Admin-side only. Adds the two approver columns, the second of which names Clari5Pay staff.
   *  Deliberately its own prop rather than a viewerRole check: one call site passes viewerRole
   *  dynamically (`user.role`), so role is not a safe gate for a client-visible leak.
   *  Never set it on a merchant-facing table — see clientApproverLabel in helpers.ts. */
  internal?: boolean;
}

// Pick the per-row action button based on mode + transaction type + status.
const rowAction = (mode: ActionMode, t: Transaction): { label: string; action: string; variant: 'primary' | 'ghost'; icon: IconName } | null => {
  const { status, type } = t;
  const isDeposit = type.startsWith('DEPOSIT');
  // Secure Payment Link deposit: the player pays and submits proof on the hosted page, so there
  // is no slip step on the merchant's side.
  if (t.secureDelivery) {
    if (mode === 'merchant') return { label: 'View Details', action: 'view', variant: 'ghost', icon: 'view' };
    if (mode === 'admin' && status === 'ACCOUNT_SUBMITTED') return { label: 'Manage Link', action: 'manage', variant: 'ghost', icon: 'link' };
  }
  // ── Card deposit ──────────────────────────────────────────────────────────────────────────
  // Only the wording of the operator's payment step differs, plus the Admin's first hop — which
  // sends a payment gateway link instead of an account. Everything else, including the Admin's
  // "Mark Deposited" once the reviewer approves, is the shared deposit handling below.
  if (isCardDeposit(t)) {
    if (mode === 'admin' && status === 'ACCOUNT_REQUESTED') {
      return { label: 'Submit Link', action: 'manage', variant: 'primary', icon: 'link' };
    }
    if (mode === 'merchant') {
      if (status === 'ACCOUNT_SUBMITTED') return { label: 'Pay & Upload Slip', action: 'slip', variant: 'primary', icon: 'upload' };
      if (status === 'RESUBMITTED') return { label: 'Re-upload Slip', action: 'slip', variant: 'primary', icon: 'refresh' };
      return { label: 'View Details', action: 'view', variant: 'ghost', icon: 'view' };
    }
  }
  if (mode === 'admin') {
    // Deposits reach the admin (SLIP_SUBMITTED) only after Supervisor approval; withdrawals/
    // settlements (SLIP_SUBMITTED) only after Manager approval. Legacy withdrawals may still
    // sit in ACCOUNT_REQUESTED.
    if (isDeposit && status === 'ACCOUNT_REQUESTED') return { label: 'Choose Account', action: 'manage', variant: 'primary', icon: 'bank' };
    if (isDeposit && status === 'SLIP_SUBMITTED') return { label: 'Mark Deposited', action: 'manage', variant: 'primary', icon: 'approve' };
    if (!isDeposit && (status === 'ACCOUNT_REQUESTED' || status === 'SLIP_SUBMITTED')) return { label: 'Pay & Complete', action: 'manage', variant: 'primary', icon: 'amount' };
    return { label: 'View Details', action: 'view', variant: 'ghost', icon: 'view' };
  }
  if (mode === 'merchant') {
    // Slip upload: awaiting payment (ACCOUNT_SUBMITTED) or returned by a Supervisor (RESUBMITTED).
    if (isDeposit && status === 'ACCOUNT_SUBMITTED') return { label: 'Pay / Submit Proof', action: 'slip', variant: 'primary', icon: 'upload' };
    if (isDeposit && status === 'RESUBMITTED') return { label: 'Re-submit Proof', action: 'slip', variant: 'primary', icon: 'refresh' };
    return { label: 'View Details', action: 'view', variant: 'ghost', icon: 'view' };
  }
  if (mode === 'view') return { label: 'View', action: 'view', variant: 'ghost', icon: 'view' };
  return null;
};

const typeColor = (type: string): { color: string; bg: string } => {
  if (type.startsWith('DEPOSIT')) return { color: T.success, bg: T.successBg };
  if (type.startsWith('WITHDRAWAL')) return { color: T.danger, bg: T.dangerBg };
  return { color: T.info, bg: T.infoBg };
};

const TxTable: React.FC<TxTableProps> = ({ txns, onAction, actionMode = 'none', viewerRole, loading, internal = false }) => {
  // No action handler (e.g. the dashboard preview) → drop the Action column entirely.
  const showAction = !!onAction && actionMode !== 'none';
  const headers = ['Reference Number', (viewerRole === 'ADMIN' || viewerRole === 'SUPER_ADMIN') ? 'Receiver Name' : 'Merchant Name', 'Membership - Member', 'Type', 'Amount', 'Date', 'Status'];
  // Sits after Status and before Action, matching the Reports table's column order.
  // "Approved By" (the merchant's own approver) is deliberately NOT a column here — this listing
  // shows only the Admin who processed the transaction. The merchant approver is still recorded,
  // still returned by the API, and still present in the Reports table and every export/PDF.
  if (internal) headers.push('Approved By (Admin)');
  if (showAction) headers.push('Action');
  if (loading) return <div style={{ overflowX: 'auto' }}><TableSkeleton rows={6} cols={headers.length} /></div>;
  return (
  <div style={{ overflowX: 'auto' }}>
    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
      <thead>
        <tr style={{ background: T.canvas }}>
          {headers.map(h => (
            <th key={h} style={{ padding:'10px 14px',textAlign:'left',fontSize:10,fontWeight:800,color:T.textMuted,textTransform:'uppercase',letterSpacing:'0.06em',borderBottom:`2px solid ${T.border}` }}>{h}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {txns.length === 0 && (
          <tr><td colSpan={headers.length} style={{ padding:32,textAlign:'center',color:T.textMuted,fontSize:13 }}>No transactions found</td></tr>
        )}
        {txns.map((t, i) => {
          const tc = typeColor(t.type);
          return (
            <tr key={t.id} className="c5-row-in"
              style={{ background: i % 2 === 0 ? T.surface : '#f8faff', ['--c5-i' as any]: Math.min(i, 12) }}>
              <td style={{ padding:'11px 14px' }}>
                <span style={{ display:'inline-flex',alignItems:'center',gap:6 }}>
                  <span style={{ fontWeight:700,color:T.textMain }}>{t.ref}</span>
                  <CopyButton value={t.ref} stop title="Copy reference number" />
                </span>
              </td>
              <td style={{ padding:'11px 14px',color:T.textMain,fontWeight:700 }}>{t.merchant}</td>
              <td style={{ padding:'11px 14px',color:T.textMain,fontWeight:600 }}>{memberLabel(t.memberId, t.member)}</td>
              <td style={{ padding:'11px 14px' }}>
                <span style={{ padding:'2px 8px',borderRadius:6,fontSize:11,fontWeight:700,background:tc.bg,color:tc.color,whiteSpace:'nowrap' }}>
                  {typeLabel(t.type)}
                </span>
                {t.type.startsWith('DEPOSIT') && t.depositType && (
                  <div style={{ fontSize:10,color:T.textMuted,marginTop:3 }}>{depositTypeLabel(t.depositType)}</div>
                )}
                {/* Crypto Balance module: identify crypto rows inline — never hidden from the
                    normal ledger, just clearly badged (deposit + withdrawal legs alike). */}
                {isCryptoTx(t) && (
                  <div style={{ marginTop:3 }}>
                    <span style={{ display:'inline-flex',alignItems:'center',gap:3,padding:'2px 7px',borderRadius:6,fontSize:9.5,fontWeight:800,background:'#fff4de',color:'#b8860b',whiteSpace:'nowrap',letterSpacing:'0.03em' }}>
                      <Icon name="crypto" size={10} weight="fill" /> CRYPTO
                    </span>
                  </div>
                )}
              </td>
              <td style={{ padding:'11px 14px',fontWeight:800,color:T.textMain }}>{fmt(t.amount)}</td>
              <td style={{ padding:'11px 14px',color:T.textMuted,whiteSpace:'nowrap' }}>{formatIstParts(t.date, t.time)}</td>
              <td style={{ padding:'11px 14px' }}>
                <Badge status={t.status} type={t.type} viewerRole={viewerRole} approverRole={t.approverRole} depositType={t.depositType} secureDelivery={t.secureDelivery}/>
                {shownSecureStatus(t) && <span style={{ marginLeft:6 }}><SecureStatusChip status={shownSecureStatus(t)!}/></span>}
                {t.highRisk && (
                  <span style={{ display:'inline-flex',alignItems:'center',gap:3,marginLeft:6,padding:'2px 8px',borderRadius:6,fontSize:10,fontWeight:800,background:'#fdecea',color:'#b71c1c',whiteSpace:'nowrap',letterSpacing:'0.04em' }}><Icon name="warning" size={11} weight="fill" /> HIGH RISK</span>
                )}
              </td>
              {internal && (
                <td style={{ padding:'11px 14px',color:T.textMain,fontWeight:600,whiteSpace:'nowrap' }}>
                  {(t.processedBy || '').trim() || '—'}
                </td>
              )}
              {showAction && (
                <td style={{ padding:'11px 14px' }}>
                  {(() => {
                    const a = rowAction(actionMode, t);
                    if (!a) return <span style={{ color:T.textLight }}>—</span>;
                    const button = <Btn size="sm" variant={a.variant} onClick={() => onAction!(t, a.action)}><Icon name={a.icon} size={14} /> {a.label}</Btn>;
                    if (actionMode !== 'merchant' || !t.secureLink) return button;
                    return <span style={{ display:'inline-flex',flexDirection:'column',gap:6,alignItems:'flex-start' }}>{button}<SecureLinkActions link={t.secureLink}/></span>;
                  })()}
                </td>
              )}
            </tr>
          );
        })}
      </tbody>
    </table>
  </div>
  );
};

export default TxTable;
