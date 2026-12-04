/* Toast notification system */

const TOAST_MAX_VISIBLE = 5;
const TOAST_DURATION = { success: 3000, info: 4000, error: 0 };

function _toastLabel(key, fallback) {
  if (typeof window.t !== 'function') return fallback;
  const value = window.t(key);
  return value === key ? fallback : value;
}

function _toastContainer() {
  let c = document.getElementById('toast-container');
  if (!c) {
    c = document.createElement('div');
    c.id = 'toast-container';
    c.className = 'toast-container';
    document.body.appendChild(c);
  }
  return c;
}

function _esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function _dismissToast(el) {
  if (!el || el.classList.contains('out')) return;
  el.classList.add('out');
  const remove = () => el.remove();
  el.addEventListener('animationend', remove, { once: true });
  window.setTimeout(remove, 400);
}

function _trimToasts(container) {
  const items = Array.from(container.querySelectorAll('.toast:not(.toast-progress)'));
  while (items.length > TOAST_MAX_VISIBLE) {
    const oldest = items.shift();
    if (oldest) oldest.remove();
  }
}

function _scheduleToastDismiss(el, delay) {
  if (!delay) return;
  let remaining = delay;
  let startedAt = 0;
  let timer = 0;
  const start = () => {
    startedAt = Date.now();
    timer = window.setTimeout(() => _dismissToast(el), remaining);
  };
  const pause = () => {
    if (!timer) return;
    window.clearTimeout(timer);
    timer = 0;
    remaining = Math.max(0, remaining - (Date.now() - startedAt));
  };
  el.addEventListener('mouseenter', pause);
  el.addEventListener('mouseleave', start);
  el.addEventListener('focusin', pause);
  el.addEventListener('focusout', start);
  start();
}

function showToast(message, type = 'success') {
  const tone = type === 'error' ? 'error' : (type === 'info' ? 'info' : 'success');
  const icon = tone === 'success'
    ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>'
    : tone === 'error'
      ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'
      : '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>';
  const el = document.createElement('div');
  el.className = `toast toast-${tone}`;
  el.setAttribute('role', tone === 'error' ? 'alert' : 'status');
  el.innerHTML = `<div class="toast-icon">${icon}</div><div class="toast-content">${_esc(message)}</div>`;

  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'toast-close';
  const closeLabel = _toastLabel('common.dismiss', '关闭通知');
  close.setAttribute('aria-label', closeLabel);
  close.setAttribute('title', closeLabel);
  close.innerHTML = '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M6 6l12 12"/><path d="M18 6 6 18"/></svg>';
  close.addEventListener('click', () => _dismissToast(el));
  el.appendChild(close);

  const container = _toastContainer();
  container.appendChild(el);
  _trimToasts(container);
  _scheduleToastDismiss(el, TOAST_DURATION[tone] || 0);
}

/**
 * Show a persistent progress toast that stays open until finish() is called.
 *
 * @param {string} label  Initial label text shown inside the toast.
 * @returns {{ update(done, total): void, finish(msg, type?): void, dismiss(): void }}
 *
 * Usage:
 *   const p = showProgressToast('正在刷新 Usage…');
 *   p.update(10, 50);          // update progress bar and counter
 *   p.finish('完成：50 个', 'success');  // switch to result state, auto-dismiss
 */
function showProgressToast(label) {
  const SPIN = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" style="animation:spin .8s linear infinite"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>';

  const el = document.createElement('div');
  el.className = 'toast toast-info toast-progress';
  el.innerHTML = `
    <div class="toast-icon">${SPIN}</div>
    <div class="toast-content">
      <div class="toast-progress-label">${_esc(label)}</div>
      <div class="toast-progress-track"><div class="toast-progress-fill" style="width:0%"></div></div>
    </div>
    <span class="toast-progress-count"></span>`;
  _toastContainer().appendChild(el);

  const iconEl  = el.querySelector('.toast-icon');
  const labelEl = el.querySelector('.toast-progress-label');
  const fill    = el.querySelector('.toast-progress-fill');
  const countEl = el.querySelector('.toast-progress-count');

  function _dismiss() {
    el.classList.add('out');
    el.addEventListener('animationend', () => el.remove(), { once: true });
  }

  return {
    update(done, total) {
      const pct = total > 0 ? Math.min(100, Math.round(done / total * 100)) : 0;
      fill.style.width = pct + '%';
      countEl.textContent = total > 0 ? `${done} / ${total}` : `${done}`;
    },
    finish(msg, type = 'success') {
      const tone = type === 'error' ? 'error' : 'success';
      const icon = tone === 'success'
        ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>'
        : '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>';
      el.className = `toast toast-${tone}`;
      iconEl.innerHTML = icon;
      fill.style.width = '100%';
      labelEl.textContent = msg;
      countEl.textContent = '';
      setTimeout(_dismiss, 3000);
    },
    dismiss: _dismiss,
  };
}
