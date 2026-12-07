// Which portal this build is. Set at build time via VITE_PORTAL; the same codebase is
// built once per portal (merchant / admin / superadmin) plus an 'app' chooser landing.
// 'pay' is the player payment portal (frontend-pay build, VITE_PORTAL=pay): an unauthenticated,
// standalone page served at the player subdomain that renders ONLY the hosted secure-payment page.
export type Portal = 'merchant' | 'admin' | 'superadmin' | 'app' | 'pay';

export const PORTAL: Portal = ((import.meta.env.VITE_PORTAL as Portal) || 'app');

// True for a Demo/UAT build (VITE_APP_ENV=demo — see Dockerfile). Drives the DemoBanner
// and the SA-only Demo Tools page; a Production build (unset) never sees either.
export const IS_DEMO = import.meta.env.VITE_APP_ENV === 'demo';

// Secure Payment Links — build-time feature gate (VITE_SECURE_LINKS=true, set in the Dockerfile and
// mirrored by the backend SECURE_LINKS_ENABLED). OFF by default, so a build ships the player /pay
// route and secure affordances dark until the feature is explicitly enabled. NOTE: the merchant and
// admin secure PANELS are data-driven (they render whenever a transaction's secureDelivery is set),
// so an already-secured deposit is always redacted correctly even if a build has the flag off; the
// flag gates the unauthenticated player page and the 'pay' portal build.
export const SECURE_LINKS_ENABLED = import.meta.env.VITE_SECURE_LINKS === 'true';

// Merchant "Send To Approval" (Authorized Approver) — now GA on Production as well as Demo, so it
// is NOT tied to IS_DEMO. To turn the merchant feature off, set this to false (and the backend
// SEND_TO_APPROVAL_ENABLED). The Agent module's approval stays IS_DEMO-gated, separately.
export const SEND_TO_APPROVAL_ENABLED = true;

// The single role each role-portal admits (undefined = no restriction, e.g. the chooser).
export const PORTAL_ROLE: Partial<Record<Portal, string>> = {
  merchant: 'MERCHANT',
  admin: 'ADMIN',
  superadmin: 'SUPER_ADMIN',
};

export const PORTAL_NAME: Record<Portal, string> = {
  merchant: 'Merchant Portal',
  admin: 'Admin Portal',
  superadmin: 'Super Admin Portal',
  app: 'Clari5Pay',
  pay: 'Clari5Pay Secure Payment',
};

// Portal base URLs — overridable at build time (see Dockerfile ARGs) so the same
// codebase can be built for Demo/UAT against different subdomains. Defaults are
// byte-identical to the previous hardcoded Production values.
const MERCHANT_URL = import.meta.env.VITE_MERCHANT_URL || 'https://win365jackpot.com';
const ADMIN_URL = import.meta.env.VITE_ADMIN_URL || 'https://admin.win365jackpot.com';
const SA_URL = import.meta.env.VITE_SA_URL || 'https://sa.win365jackpot.com';

// Where an account of each role should sign in.
export const ROLE_PORTAL_URL: Record<string, string> = {
  MERCHANT: MERCHANT_URL,
  ADMIN: ADMIN_URL,
  SUPER_ADMIN: SA_URL,
};

// Cards shown on the app.win365jackpot.com chooser landing.
export const PORTAL_LINKS = [
  { name: 'Merchant Portal', url: MERCHANT_URL, icon: 'merchants', desc: 'Deposits, withdrawals & settlements' },
  { name: 'Admin Portal', url: ADMIN_URL, icon: 'admin-management', desc: 'Process requests & manage merchants' },
  { name: 'Super Admin Portal', url: SA_URL, icon: 'crown', desc: 'Platform oversight & admin accounts' },
];

// True if a user with this role may use the current portal.
export function roleAllowedHere(role: string): boolean {
  const need = PORTAL_ROLE[PORTAL];
  return !need || role === need;
}
