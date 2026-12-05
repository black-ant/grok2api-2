/* Shared confirmation dialog for destructive admin actions. */

(function () {
  let overlay = null;
  let resolver = null;
  let returnFocus = null;

  function label(key, fallback) {
    if (typeof window.t !== 'function') return fallback;
    const value = window.t(key);
    return !value || value === key ? fallback : value;
  }

  function ensureDialog() {
    if (overlay) return overlay;
    overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.id = 'shared-confirm-overlay';
    overlay.setAttribute('aria-hidden', 'true');
    overlay.innerHTML = `
      <div class="modal" role="dialog" aria-modal="true" aria-labelledby="shared-confirm-title">
        <div class="modal-title" id="shared-confirm-title"></div>
        <div class="text-xs text-muted" id="shared-confirm-message" style="line-height:1.7"></div>
        <div class="modal-footer">
          <button type="button" class="btn btn-ghost" data-confirm-cancel></button>
          <button type="button" class="btn btn-primary" data-confirm-ok></button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (event) => {
      if (event.target === overlay) settle(false);
    });
    overlay.querySelector('[data-confirm-cancel]').addEventListener('click', () => settle(false));
    overlay.querySelector('[data-confirm-ok]').addEventListener('click', () => settle(true));
    return overlay;
  }

  function settle(value) {
    if (!resolver) return;
    const resolve = resolver;
    resolver = null;
    overlay.classList.remove('open');
    overlay.setAttribute('aria-hidden', 'true');
    window.deactivateFocusTrap?.(overlay);
    const target = returnFocus;
    returnFocus = null;
    if (target && document.contains(target)) target.focus();
    resolve(value);
  }

  function confirmAction(options) {
    const opts = typeof options === 'string' ? { message: options } : (options || {});
    if (resolver) settle(false);
    const dialog = ensureDialog();
    returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dialog.querySelector('#shared-confirm-title').textContent = opts.title || label('common.confirmTitle', '请确认');
    dialog.querySelector('#shared-confirm-message').textContent = opts.message || '';
    const cancel = dialog.querySelector('[data-confirm-cancel]');
    const ok = dialog.querySelector('[data-confirm-ok]');
    cancel.textContent = opts.cancelText || label('common.cancel', '取消');
    ok.textContent = opts.confirmText || label('common.confirm', '确认');
    ok.classList.toggle('is-danger', Boolean(opts.danger));
    dialog.classList.add('open');
    dialog.setAttribute('aria-hidden', 'false');
    window.activateFocusTrap?.(dialog);
    window.setTimeout(() => ok.focus(), 0);
    return new Promise((resolve) => { resolver = resolve; });
  }

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !resolver) return;
    event.preventDefault();
    settle(false);
  });

  window.confirmAction = confirmAction;
})();
