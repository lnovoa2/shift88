import { $ } from './render';

let _authEmail = '';
let _cooldownTimer: ReturnType<typeof setInterval> | null = null;
let _postAuthCallback: (() => void) | null = null;

export function setPostAuthCallback(fn: () => void): void {
  _postAuthCallback = fn;
}

export function showAuthOverlay(): void {
  document.body.classList.add('locked');
  $('authOverlay').style.display = 'flex';
  _resetToStep1();
}

export function hideAuthOverlay(): void {
  $('authOverlay').style.display = 'none';
  document.body.classList.remove('locked');
  if (_cooldownTimer) { clearInterval(_cooldownTimer); _cooldownTimer = null; }
}

function _resetToStep1(): void {
  if (_cooldownTimer) { clearInterval(_cooldownTimer); _cooldownTimer = null; }
  $('authStep1').style.display = '';
  $('authStep2').style.display = 'none';
  ($('authEmail') as HTMLInputElement).value = _authEmail || '';
  $('authEmailError').textContent = '';
  ($('authSendBtn') as HTMLButtonElement).disabled = false;
}

function _showStep2(email: string, cooldownSec: number): void {
  _authEmail = email;
  $('authStep1').style.display = 'none';
  $('authStep2').style.display = '';
  $('authStep2Sub').textContent = `Enter the 6-digit code sent to ${email}.`;
  ($('authCode') as HTMLInputElement).value = '';
  $('authCodeError').textContent = '';
  ($('authVerifyBtn') as HTMLButtonElement).disabled = false;
  _startCooldown(cooldownSec);
}

function _startCooldown(sec: number): void {
  if (_cooldownTimer) clearInterval(_cooldownTimer);
  let remaining = sec;
  const btn = $('authResendBtn') as HTMLButtonElement;
  const timer = $('authCooldownTimer');
  btn.disabled = true;
  timer.textContent = ` (${remaining}s)`;
  _cooldownTimer = setInterval(() => {
    remaining--;
    if (remaining <= 0) {
      clearInterval(_cooldownTimer!);
      _cooldownTimer = null;
      btn.disabled = false;
      timer.textContent = '';
    } else {
      timer.textContent = ` (${remaining}s)`;
    }
  }, 1000);
}

async function _doSendCode(email: string): Promise<void> {
  ($('authSendBtn') as HTMLButtonElement).disabled = true;
  $('authEmailError').textContent = '';
  const cooldown = window.__MG_CONFIG__.authCooldownSec;
  ($('authResendBtn') as HTMLButtonElement).disabled = true;
  try {
    const res = await fetch('/api/auth/request-code', {
      method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    const body = await res.json().catch(() => ({})) as Record<string, unknown>;
    if (res.status === 200) {
      _showStep2(email, (body.cooldown_seconds as number) || cooldown);
    } else if (res.status === 403) {
      $('authEmailError').textContent = 'This email is not authorized to access the dashboard.';
      ($('authSendBtn') as HTMLButtonElement).disabled = false;
    } else if (res.status === 429) {
      const s = (body.retry_after as number) || cooldown;
      $('authEmailError').textContent = `Too many requests. Try again in ${s} seconds.`;
      ($('authSendBtn') as HTMLButtonElement).disabled = false;
    } else {
      $('authEmailError').textContent = (body.detail as string) || (body.error as string) || 'Failed to send code. Try again.';
      ($('authSendBtn') as HTMLButtonElement).disabled = false;
    }
  } catch (_err) {
    $('authEmailError').textContent = 'Network error. Please try again.';
    ($('authSendBtn') as HTMLButtonElement).disabled = false;
  } finally {
    if (!_cooldownTimer) ($('authResendBtn') as HTMLButtonElement).disabled = false;
  }
}

async function _doVerifyCode(email: string, code: string): Promise<void> {
  ($('authVerifyBtn') as HTMLButtonElement).disabled = true;
  $('authCodeError').textContent = '';
  try {
    const res = await fetch('/api/auth/verify-code', {
      method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, code }),
    });
    const body = await res.json().catch(() => ({})) as Record<string, unknown>;
    if (res.status === 200 && body.token) {
      const token = body.token as string;
      localStorage.setItem('mg.jwt', token);
      if (body.expires_at_epoch) {
        localStorage.setItem('mg.jwt_exp', String(body.expires_at_epoch));
      }
      if (window.__MG_CONFIG__.authEnabled) $('logoutBtn').style.display = '';
      hideAuthOverlay();
      _postAuthCallback?.();
    } else if (res.status === 401) {
      const err = (body.error as string) || '';
      if (err === 'expired_code') {
        _resetToStep1();
        $('authEmailError').textContent = 'Code has expired. Please request a new one.';
      } else {
        $('authCodeError').textContent = 'Invalid code. Please try again.';
        ($('authVerifyBtn') as HTMLButtonElement).disabled = false;
      }
    } else if (res.status === 429) {
      _resetToStep1();
      $('authEmailError').textContent = 'Too many attempts. Please request a new code.';
    } else if (res.status === 404) {
      _resetToStep1();
      $('authEmailError').textContent = 'No pending code. Please request a new one.';
    } else {
      $('authCodeError').textContent = (body.detail as string) || (body.error as string) || 'Verification failed. Try again.';
      ($('authVerifyBtn') as HTMLButtonElement).disabled = false;
    }
  } catch (_err) {
    $('authCodeError').textContent = 'Network error. Please try again.';
    ($('authVerifyBtn') as HTMLButtonElement).disabled = false;
  }
}

export function _doLogout(stopPollFn: () => void, stopSseFn: () => void): void {
  localStorage.removeItem('mg.jwt');
  localStorage.removeItem('mg.jwt_exp');
  stopPollFn();
  stopSseFn();
  $('logoutBtn').style.display = 'none';
  showAuthOverlay();
}

export function initAuth(stopPollFn: () => void, stopSseFn: () => void): void {
  const authEnabled = window.__MG_CONFIG__.authEnabled;
  if (!authEnabled) return;

  const storedToken = localStorage.getItem('mg.jwt') || '';
  const storedExp = parseFloat(localStorage.getItem('mg.jwt_exp') || '0');
  if (!storedToken || storedExp < Date.now() / 1000 + 30) {
    localStorage.removeItem('mg.jwt');
    localStorage.removeItem('mg.jwt_exp');
    showAuthOverlay();
  } else {
    $('logoutBtn').style.display = '';
  }

  setInterval(() => {
    if (!localStorage.getItem('mg.jwt')) return;
    const exp = parseFloat(localStorage.getItem('mg.jwt_exp') || '0');
    if (exp < Date.now() / 1000 + 30) { _doLogout(stopPollFn, stopSseFn); }
  }, 60000);

  $('logoutBtn').addEventListener('click', () => _doLogout(stopPollFn, stopSseFn));

  $('authSendBtn').addEventListener('click', () => {
    const email = (($('authEmail') as HTMLInputElement).value || '').trim().toLowerCase();
    if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      $('authEmailError').textContent = 'Please enter a valid email address.';
      return;
    }
    _doSendCode(email);
  });

  $('authEmail').addEventListener('keydown', (e: KeyboardEvent) => {
    if (e.key === 'Enter') ($('authSendBtn') as HTMLButtonElement).click();
  });

  $('authVerifyBtn').addEventListener('click', () => {
    const code = (($('authCode') as HTMLInputElement).value || '').trim();
    if (!code || !/^\d{6}$/.test(code)) {
      $('authCodeError').textContent = 'Enter a 6-digit code.';
      return;
    }
    _doVerifyCode(_authEmail, code);
  });

  $('authCode').addEventListener('keydown', (e: KeyboardEvent) => {
    if (e.key === 'Enter') ($('authVerifyBtn') as HTMLButtonElement).click();
  });

  $('authCode').addEventListener('input', () => {
    const input = $('authCode') as HTMLInputElement;
    input.value = input.value.replace(/\D/g, '').slice(0, 6);
  });

  $('authResendBtn').addEventListener('click', () => {
    if (_authEmail) {
      _resetToStep1();
      void _doSendCode(_authEmail);
    }
  });

  $('authBackBtn').addEventListener('click', _resetToStep1);

  // Listen for 401 events from api.ts
  window.addEventListener('mg:unauthorized', () => {
    stopPollFn();
    stopSseFn();
    showAuthOverlay();
  });
}
