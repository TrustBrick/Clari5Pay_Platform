import type { NavItem, User, UserRole } from '../types';
import { IS_DEMO, SECURE_LINKS_ENABLED } from './portal';

// The Blog module has been merged into News — there is no separate Blog menu.

export const NAV: Record<UserRole, NavItem[]> = {
  MERCHANT: [
    { key: 'dashboard', icon: 'dashboard', label: 'Dashboard' },
    { key: 'deposit', icon: 'deposit', label: 'Deposit Management' },
    ...(SECURE_LINKS_ENABLED ? [{ key: 'secure-links', icon: 'deposit', label: 'Secure Payment Links' } as NavItem] : []),
    { key: 'withdrawal', icon: 'withdrawal', label: 'Withdrawal Management' },
    { key: 'settlement', icon: 'settlement', label: 'Settlement Requests' },
    { key: 'approvals', icon: 'approvals', label: 'Approvals' },
    { key: 'cancel', icon: 'cancel', label: 'Cancel Request' },
    { key: 'transactions', icon: 'transactions', label: 'Transactions' },
    // Agent Management — Non-EPS agents (Supervisor & Manager only). Demo-gated until the
    // module is complete (see navForUser gate + App.tsx pageAllowed). Agents never log in.
    {
      key: 'agent-mgmt', icon: 'users', label: 'Management',
      children: [
        { key: 'agent-dashboard', icon: 'dashboard', label: 'Dashboard' },
        { key: 'agents', icon: 'agent', label: 'Agents' },
        { key: 'agent-accounts', icon: 'bank', label: 'Accounts' },
      ],
    },
    { key: 'kyc', icon: 'kyc', label: 'KYC Management' },
    { key: 'reports', icon: 'reports', label: 'Reports' },
    { key: 'risk-mgmt', icon: 'risk-management', label: 'Risk Management' },
    { key: 'templates', icon: 'templates', label: 'All Templates View' },
    { key: 'balance', icon: 'balance', label: 'Balance Enquiry' },
    { key: 'risk', icon: 'risk-analysis', label: 'Risk Analysis' },
    { key: 'news', icon: 'news', label: 'News' },
    { key: 'support', icon: 'support', label: 'Customer Support' },
    { key: 'profile', icon: 'profile', label: 'Profile' },
  ],
  ADMIN: [
    { key: 'admin-dashboard', icon: 'dashboard', label: 'Dashboard' },
    { key: 'admin-merchants', icon: 'merchants', label: 'Merchants' },
    { key: 'admin-active-users', icon: 'active-users', label: 'Active Users' },
    { key: 'admin-support', icon: 'support', label: 'Support Management' },
    { key: 'admin-analytics', icon: 'merchant-analytics', label: 'Merchant Analytics' },
    { key: 'admin-reports', icon: 'reports', label: 'Reports' },
    { key: 'admin-transactions', icon: 'transactions', label: 'All Transactions' },
    { key: 'admin-accounts', icon: 'account-management', label: 'Account Management' },
    ...(SECURE_LINKS_ENABLED ? [{ key: 'admin-secure-dist', icon: 'account-management', label: 'Secure Bank Distribution' } as NavItem] : []),
    // Agent Management — READ-ONLY monitoring of the Merchant-portal Agent Module. Same dropdown
    // treatment (and the same orange agent accent) the Merchant portal's Management menu uses.
    // Demo-gated exactly like that menu and like the backend routes, which are only mounted when
    // ENVIRONMENT=demo, so this never appears on Production.
    ...(IS_DEMO ? [{
      key: 'admin-agent-mgmt', icon: 'agent', label: 'Agent Management',
      children: [
        { key: 'admin-agent-dashboard', icon: 'dashboard', label: 'Dashboard' },
        { key: 'admin-agent-txns', icon: 'transactions', label: 'Transactions' },
        { key: 'admin-agents', icon: 'agent', label: 'Agents' },
      ],
    } as NavItem] : []),
    { key: 'kyc', icon: 'kyc', label: 'KYC Management' },
    { key: 'risk-mgmt', icon: 'risk-management', label: 'Risk Management' },
    { key: 'complaints', icon: 'complaints', label: 'Complaint Management' },
    { key: 'news', icon: 'news', label: 'News' },
    { key: 'admin-whatsapp', icon: 'telegram', label: 'Telegram Management' },
    { key: 'admin-automation', icon: 'settings', label: 'Automation Control' },
    { key: 'profile', icon: 'profile', label: 'Profile' },
  ],
  SUPER_ADMIN: [
    { key: 'sa-dashboard', icon: 'platform-overview', label: 'Platform Overview' },
    { key: 'sa-admins', icon: 'admin-management', label: 'Admin Management' },
    { key: 'sa-active-users', icon: 'active-users', label: 'Active Users' },
    { key: 'sa-support', icon: 'support', label: 'Support Management' },
    { key: 'sa-analytics', icon: 'merchant-analytics', label: 'Merchant Analytics' },
    { key: 'sa-reports', icon: 'reports', label: 'Reports' },
    { key: 'risk-mgmt', icon: 'risk-management', label: 'Risk Management' },
    { key: 'complaints', icon: 'complaints', label: 'Complaint Management' },
    { key: 'sa-news', icon: 'news', label: 'News Management' },
    { key: 'sa-logs', icon: 'system-logs', label: 'System Logs' },
    { key: 'sa-audit', icon: 'audit-logs', label: 'Audit Logs' },
    // Demo/UAT builds only (VITE_APP_ENV=demo) — never shown in Production.
    ...(IS_DEMO ? [{ key: 'sa-demo', icon: 'demo-tools', label: 'Demo Tools' }] : []),
    { key: 'profile', icon: 'profile', label: 'Profile' },
  ],
  // Support agents use the separate Customer Support portal.
  SUPPORT_AGENT: [
    { key: 'profile', icon: 'profile', label: 'Profile' },
  ],
};

export const PAGE_TITLES: Record<string, string> = {
  dashboard: 'Dashboard',
  deposit: 'Deposit Management',
  'secure-links': 'Secure Payment Links',
  'admin-secure-dist': 'Secure Bank Distribution',
  withdrawal: 'Withdrawal Management',
  settlement: 'Settlement Requests',
  approvals: 'Approvals',
  cancel: 'Cancel Request',
  transactions: 'Transactions',
  'agent-mgmt': 'Management',
  'agent-overview': 'Overview',
  'agent-dashboard': 'Dashboard',
  agents: 'Agents',
  'agent-accounts': 'Accounts',
  'agent-transactions': 'Agent Transactions',
  'agent-unassigned': 'Unassigned Transactions',
  'agent-deposit-req': 'Agent Deposit Request',
  'agent-withdrawal-req': 'Agent Withdrawal Request',
  'agent-deposit-mgmt': 'Deposit Request',
  'agent-withdrawal-mgmt': 'Withdrawal Request',
  'agent-settlement-mgmt': 'Settlement Request',
  'agent-approvals': 'Approvals',
  'agent-all-txns': 'All Transactions',
  'agent-txn-reports': 'Reports',
  'agent-manage': 'Manage Transaction',
  'agent-audit': 'Agent Audit Trail',
  'agent-reports': 'Agent Reports',
  kyc: 'KYC Management',
  reports: 'Reports',
  'risk-mgmt': 'Risk Management',
  complaints: 'Complaint Management',
  templates: 'All Templates View',
  balance: 'Balance Enquiry',
  risk: 'Risk Analysis',
  news: 'News & Updates',
  support: 'Customer Support',
  profile: 'Profile',
  notifications: 'Notifications',
  'admin-dashboard': 'Dashboard',
  'admin-merchants': 'Merchants',
  'admin-active-users': 'Active Users',
  'admin-support': 'Support Management',
  'admin-analytics': 'Merchant Analytics',
  'admin-reports': 'Reports',
  'admin-transactions': 'All Transactions',
  'admin-accounts': 'Account Management',
  'admin-agent-mgmt': 'Agent Management',
  'admin-agent-dashboard': 'Agent Dashboard',
  'admin-agent-txns': 'Agent Transactions',
  'admin-agents': 'Agents',
  'admin-whatsapp': 'Telegram Management',
  'admin-automation': 'Automation Control',
  'sa-dashboard': 'Platform Overview',
  'sa-admins': 'Admin Management',
  'sa-active-users': 'Active Users',
  'sa-support': 'Support Management',
  'sa-analytics': 'Merchant Analytics',
  'sa-reports': 'Reports',
  'sa-news': 'News Management',
  'sa-logs': 'System Logs',
  'sa-audit': 'Audit Logs',
  'sa-demo': 'Demo Tools',
};

// Sidebar pages permitted per merchant role (drives the dynamic sidebar).
// Maintain Profile + Profile collapse to a single Profile link.
// Customer Support is available to every merchant role (default for all merchants).
export const MERCHANT_ROLE_NAV: Record<string, string[]> = {
  DEO: ['dashboard', 'deposit', 'secure-links', 'withdrawal', 'cancel', 'transactions', 'agent-mgmt', 'kyc', 'reports', 'risk-mgmt', 'news', 'support', 'profile'],
  DEPOSIT_OPERATOR: ['dashboard', 'deposit', 'secure-links', 'cancel', 'transactions', 'agent-mgmt', 'reports', 'risk-mgmt', 'news', 'support', 'profile'],
  WITHDRAWAL_OPERATOR: ['dashboard', 'withdrawal', 'cancel', 'transactions', 'agent-mgmt', 'reports', 'risk-mgmt', 'news', 'support', 'profile'],
  SUPERVISOR: ['dashboard', 'approvals', 'settlement', 'transactions', 'agent-mgmt', 'kyc', 'reports', 'risk-mgmt', 'news', 'support', 'profile'],
  MANAGER: ['dashboard', 'approvals', 'transactions', 'agent-mgmt', 'templates', 'kyc', 'reports', 'risk-mgmt', 'news', 'support', 'profile'],
};

// The Agent Management menu, in the ONE order every role sees it. A role's entry in
// AGENT_SUBTABS decides only WHICH of these it may see, never their order — so the menu can never
// drift between roles. Hidden items simply drop out and the rest keep their positions.
const AGENT_CHILDREN: NavItem[] = [
  { key: 'agent-dashboard', icon: 'dashboard', label: 'Dashboard' },
  // Agent Overview is the operators' dashboard equivalent (Deposit/Withdrawal Operator only —
  // the DEO now has the Agent Dashboard above instead).
  { key: 'agent-overview', icon: 'dashboard', label: 'Overview' },
  { key: 'agents', icon: 'agent', label: 'Agents' },
  { key: 'agent-accounts', icon: 'bank', label: 'Accounts' },
  { key: 'agent-deposit-mgmt', icon: 'deposit', label: 'Deposit Request' },
  { key: 'agent-withdrawal-mgmt', icon: 'withdrawal', label: 'Withdrawal Request' },
  { key: 'agent-settlement-mgmt', icon: 'settlement', label: 'Settlement Request' },
  // Data Operator only — the single place agent transactions are modified.
  { key: 'agent-manage', icon: 'templates', label: 'Manage Transaction' },
  { key: 'agent-approvals', icon: 'approvals', label: 'Approvals' },
  { key: 'agent-all-txns', icon: 'transactions', label: 'All Transactions' },
  // The single Agent Reports page — the isolated financial ledger.
  { key: 'agent-txn-reports', icon: 'reports', label: 'Reports' },
];

// Per-role Agent Management sub-tabs. Supervisors/Managers are approval-only for agent payments —
// they keep the dashboard/agents/accounts/transactions/approval (Manage Transaction)/audit/reports
// tabs but NOT the operator Deposit/Withdrawal Management pages. Agent Settlement Management is
// Supervisor-only. Operators (Data/Deposit/Withdrawal) get the management pages their role permits.
const AGENT_SUBTABS: Record<string, string[]> = {
  SUPERVISOR: ['agent-all-txns', 'agent-txn-reports', 'agent-approvals', 'agent-dashboard', 'agents', 'agent-accounts', 'agent-settlement-mgmt'],
  MANAGER: ['agent-all-txns', 'agent-txn-reports', 'agent-approvals', 'agent-dashboard', 'agents', 'agent-accounts'],
  DEO: ['agent-dashboard', 'agent-all-txns', 'agent-txn-reports', 'agent-deposit-mgmt', 'agent-withdrawal-mgmt', 'agent-manage'],
  DEPOSIT_OPERATOR: ['agent-overview', 'agent-all-txns', 'agent-txn-reports', 'agent-deposit-mgmt'],
  WITHDRAWAL_OPERATOR: ['agent-overview', 'agent-all-txns', 'agent-txn-reports', 'agent-withdrawal-mgmt'],
};

/**
 * Resolve the sidebar items for a user. Merchants with a known role see only
 * the pages permitted for that role; a role-less merchant gets the full merchant
 * nav EXCEPT Settlement Requests, which is a Supervisor-only page.
 */
export const navForUser = (user: User): NavItem[] => {
  const base = NAV[user.role] || [];
  if (user.role !== 'MERCHANT') return base;
  const role = user.merchantRole ? String(user.merchantRole).toUpperCase() : '';
  const allowed = MERCHANT_ROLE_NAV[role];
  // KYC Update and Agent Management are Demo-only for now — the KYC / DigiLocker integrations
  // are not configured on Production, and the Agent Management module is still being built out
  // across phases. Hide both menus on Production; flip these to config-driven flags once ready.
  // Applied to every merchant menu via this single gate.
  const demoOnly = new Set(['kyc', 'agent-mgmt']);
  const gate = (items: NavItem[]): NavItem[] => (IS_DEMO ? items : items.filter((i) => !demoOnly.has(i.key)));
  // Role-less merchant: full menu minus Settlement Requests (Supervisor-only), KYC Update
  // (Data Operator / Supervisor / Manager only) and Agent Management (Supervisor/Manager-only).
  if (!allowed) return gate(base.filter((i) => i.key !== 'settlement' && i.key !== 'kyc' && i.key !== 'agent-mgmt'));
  const byKey = new Map(base.map((i) => [i.key, i]));
  return gate(allowed.map((k) => {
    const item = byKey.get(k);
    // Resolve Agent Management's sub-tabs to the ones this role is allowed to see.
    if (item && k === 'agent-mgmt') {
      // Filter the canonical list rather than mapping the role's array, so AGENT_CHILDREN alone
      // decides the order and a role can only remove items from it.
      const allowed = new Set(AGENT_SUBTABS[role] || []);
      return { ...item, children: AGENT_CHILDREN.filter((c) => allowed.has(c.key)) };
    }
    return item;
  }).filter((i): i is NavItem => Boolean(i)));
};
