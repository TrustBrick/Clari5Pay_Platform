/**
 * Privacy-conscious browser fingerprint generator.
 *
 * Two tiers of identification:
 *
 *   1. **Full fingerprint hash** — includes browser-specific signals (userAgent). Matches the
 *      SAME browser (including incognito on the same browser). Different browsers on the same
 *      machine produce different hashes.
 *
 *   2. **Device profile hash** — includes ONLY browser-independent signals: screen dimensions,
 *      CPU cores, GPU renderer, timezone, touch support. Matches across Chrome, Edge, Firefox
 *      and other browsers on the SAME physical machine. Less unique than the full fingerprint
 *      (many devices share the same screen + CPU + timezone), so it is a risk signal, not
 *      proof of identity, and is only meaningful when combined with an IP match.
 *
 * Both hashes are computed client-side with SHA-256; only the hashes are sent to the backend.
 * No raw component data leaves the browser.
 *
 * IMPORTANT: Browser fingerprinting is probabilistic and NOT a guaranteed physical-device
 * identifier. It can be evaded by VPNs, spoofing, or hardware changes. It is an additional
 * risk signal layered on top of the existing device-binding cookie.
 */

interface FingerprintComponents {
  userAgent: string;
  language: string;
  languages: string;
  platform: string;
  hardwareConcurrency: number;
  deviceMemory: number;
  screenWidth: number;
  screenHeight: number;
  screenColorDepth: number;
  timezoneOffset: number;
  timezone: string;
  touchSupport: boolean;
  maxTouchPoints: number;
  cookiesEnabled: boolean;
  doNotTrack: string;
  pdfViewerEnabled: boolean;
}

interface DeviceProfileComponents {
  platform: string;
  hardwareConcurrency: number;
  screenWidth: number;
  screenHeight: number;
  screenColorDepth: number;
  timezoneOffset: number;
  timezone: string;
  maxTouchPoints: number;
  gpuRenderer: string;
}

function collectComponents(): FingerprintComponents {
  const nav = navigator;
  return {
    userAgent: nav.userAgent || '',
    language: nav.language || '',
    languages: (nav.languages || []).join(','),
    platform: nav.platform || '',
    hardwareConcurrency: nav.hardwareConcurrency || 0,
    deviceMemory: (nav as any).deviceMemory || 0,
    screenWidth: screen.width || 0,
    screenHeight: screen.height || 0,
    screenColorDepth: screen.colorDepth || 0,
    timezoneOffset: new Date().getTimezoneOffset(),
    timezone: Intl?.DateTimeFormat?.()?.resolvedOptions?.()?.timeZone || '',
    touchSupport: 'ontouchstart' in window,
    maxTouchPoints: nav.maxTouchPoints || 0,
    cookiesEnabled: nav.cookieEnabled,
    doNotTrack: nav.doNotTrack || '',
    pdfViewerEnabled: (nav as any).pdfViewerEnabled ?? false,
  };
}

function getGpuRenderer(): string {
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
    if (!gl) return '';
    const ext = (gl as WebGLRenderingContext).getExtension('WEBGL_debug_renderer_info');
    if (!ext) return '';
    return (gl as WebGLRenderingContext).getParameter(ext.UNMASKED_RENDERER_WEBGL) || '';
  } catch {
    return '';
  }
}

function collectDeviceProfile(): DeviceProfileComponents {
  const nav = navigator;
  return {
    platform: nav.platform || '',
    hardwareConcurrency: nav.hardwareConcurrency || 0,
    screenWidth: screen.width || 0,
    screenHeight: screen.height || 0,
    screenColorDepth: screen.colorDepth || 0,
    timezoneOffset: new Date().getTimezoneOffset(),
    timezone: Intl?.DateTimeFormat?.()?.resolvedOptions?.()?.timeZone || '',
    maxTouchPoints: nav.maxTouchPoints || 0,
    gpuRenderer: getGpuRenderer(),
  };
}

async function sha256(message: string): Promise<string> {
  const msgBuffer = new TextEncoder().encode(message);
  const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
  const hashArray = Array.from(new Uint8Array(hashBuffer));
  return hashArray.map(b => b.toString(16).padStart(2, '0')).join('');
}

export async function generateFingerprintHash(): Promise<string> {
  try {
    const components = collectComponents();
    const raw = JSON.stringify(components);
    return await sha256(raw);
  } catch {
    return '';
  }
}

export async function generateDeviceProfileHash(): Promise<string> {
  try {
    const profile = collectDeviceProfile();
    const raw = JSON.stringify(profile);
    return await sha256(raw);
  } catch {
    return '';
  }
}
