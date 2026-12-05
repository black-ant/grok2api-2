/* Keep keyboard focus inside the topmost open dialog. */

(function () {
  const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]):not([type="hidden"]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
  const stack = [];

  function isVisible(el) {
    return el.getClientRects().length > 0;
  }

  function focusables(container) {
    return Array.from(container.querySelectorAll(FOCUSABLE)).filter(isVisible);
  }

  function onKeydown(event) {
    if (event.key !== 'Tab' || !stack.length) return;
    const container = stack[stack.length - 1].container;
    const list = focusables(container);
    if (!list.length) {
      event.preventDefault();
      return;
    }
    const first = list[0];
    const last = list[list.length - 1];
    const active = document.activeElement;
    if (!container.contains(active)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
      return;
    }
    if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function activate(container) {
    if (!container) return;
    stack.push({
      container,
      prev: document.activeElement instanceof HTMLElement ? document.activeElement : null,
    });
    if (stack.length === 1) document.addEventListener('keydown', onKeydown, true);
    // Let the caller place focus first; only move it when nothing inside has it.
    window.setTimeout(() => {
      const top = stack[stack.length - 1];
      if (!top || top.container !== container) return;
      if (container.contains(document.activeElement)) return;
      const list = focusables(container);
      if (list.length) list[0].focus();
      else if (container.hasAttribute('tabindex')) container.focus();
    }, 0);
  }

  function deactivate(container) {
    if (!stack.length) return;
    let entry = null;
    if (container) {
      for (let i = stack.length - 1; i >= 0; i--) {
        if (stack[i].container === container) {
          entry = stack.splice(i, 1)[0];
          break;
        }
      }
    } else {
      entry = stack.pop();
    }
    if (!entry) return;
    if (!stack.length) document.removeEventListener('keydown', onKeydown, true);
    const target = entry.prev;
    if (target && document.contains(target) && typeof target.focus === 'function') target.focus();
  }

  window.activateFocusTrap = activate;
  window.deactivateFocusTrap = deactivate;
})();
