/* Natural-direction swipe-to-dismiss for all <dialog> sheets and drawers. */
(() => {
  "use strict";
  if (window.DrawerGestures) return;

  const LOCK_SLOP = 10;
  const VELOCITY_THRESHOLD = 0.42;

  function dismissDirection(dialog) {
    if (!dialog) return "left";
    if (dialog.dataset.swipeClose === "right" || dialog.classList.contains("detail-drawer")) return "right";
    return "left";
  }

  function isInteractiveScrollConflict(target, dialog) {
    if (!(target instanceof Element)) return false;
    if (target.closest(".score-strip, canvas, [data-swipe-ignore], input[type='range'], select")) return true;
    const editable = target.closest("input, textarea, [contenteditable='true']");
    if (editable && editable === document.activeElement) return true;
    let node = target;
    while (node && node !== dialog && node !== document.body) {
      if (node.scrollWidth > node.clientWidth + 2) {
        const style = window.getComputedStyle(node);
        if (/(auto|scroll)/.test(style.overflowX || "")) return true;
      }
      node = node.parentElement;
    }
    return false;
  }

  function elementScale(dialog) {
    const reported = window.MutsumiViewport?.elementScale?.(dialog);
    if (Number.isFinite(reported) && reported > 0) return reported;
    if (dialog.offsetWidth > 0) {
      const ratio = dialog.getBoundingClientRect().width / dialog.offsetWidth;
      if (Number.isFinite(ratio) && ratio > 0.1) return ratio;
    }
    return 1;
  }

  function topOpenDialog() {
    const dialogs = [...document.querySelectorAll("dialog[open]")];
    return dialogs.length ? dialogs[dialogs.length - 1] : null;
  }

  function triggerClose(dialog) {
    const event = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(event);
    if (!event.defaultPrevented && dialog.open) dialog.close();
  }

  function clearInlineStyles(dialog) {
    if (!dialog) return;
    dialog.style.removeProperty("transform");
    dialog.style.removeProperty("transition");
    dialog.style.removeProperty("opacity");
    delete dialog.dataset.swipeDragging;
  }

  function createController(root = document) {
    let active = null;

    function start(x, y, target, timeStamp, pointerId = null) {
      const dialog = topOpenDialog();
      if (!dialog || dialog.dataset.closing === "1") return;
      if (target instanceof Element && isInteractiveScrollConflict(target, dialog)) return;
      const dir = dismissDirection(dialog);
      const rect = dialog.getBoundingClientRect();
      const width = Math.max(rect.width || dialog.offsetWidth || window.innerWidth || 320, 160);
      active = {
        dialog,
        dir,
        width,
        scale: elementScale(dialog),
        pointerId,
        startX: x,
        startY: y,
        lastX: x,
        lastTime: timeStamp || performance.now(),
        velocity: 0,
        offset: 0,
        locked: false,
        aborted: false,
      };
    }

    function move(x, y, timeStamp, preventDefault) {
      if (!active || active.aborted) return;
      if (!active.dialog.open) { active = null; return; }
      const dx = x - active.startX;
      const dy = y - active.startY;
      if (!active.locked) {
        if (Math.max(Math.abs(dx), Math.abs(dy)) < LOCK_SLOP) return;
        const toward = active.dir === "left" ? dx < 0 : dx > 0;
        if (!toward || Math.abs(dy) > Math.abs(dx) * 1.1) {
          active.aborted = true;
          return;
        }
        active.locked = true;
        active.dialog.dataset.swipeDragging = "1";
        active.dialog.style.transition = "none";
      }
      preventDefault?.();
      const now = timeStamp || performance.now();
      const dt = Math.max(1, now - active.lastTime);
      const step = x - active.lastX;
      active.velocity = active.velocity * 0.45 + (step / dt) * 0.55;
      active.lastX = x;
      active.lastTime = now;

      const raw = active.dir === "left" ? Math.min(0, dx) : Math.max(0, dx);
      active.offset = raw / active.scale;
      active.dialog.style.transform = `translateX(${active.offset.toFixed(1)}px)`;
      const progress = Math.min(1, Math.abs(raw) / active.width);
      if (!active.dialog.classList.contains("quick-score-drawer") && !active.dialog.classList.contains("detail-drawer")) {
        active.dialog.style.opacity = String(Math.max(0.35, 1 - progress * 0.55).toFixed(3));
      }
    }

    function finish(cancelled = false) {
      if (!active) return;
      const session = active;
      active = null;
      if (!session.locked || !session.dialog.open) {
        clearInlineStyles(session.dialog);
        return;
      }
      const rawDistance = Math.abs(session.offset * session.scale);
      const threshold = Math.min(96, session.width * 0.24);
      const directionalVelocity = session.dir === "left" ? -session.velocity : session.velocity;
      const shouldClose = !cancelled && (rawDistance >= threshold || directionalVelocity >= VELOCITY_THRESHOLD);
      const dialog = session.dialog;

      if (shouldClose) {
        const exitPx = (session.dir === "left" ? -1 : 1) * Math.max(session.width / session.scale, 280);
        dialog.style.transition = "transform 160ms ease-out, opacity 160ms ease-out";
        dialog.style.transform = `translateX(${exitPx.toFixed(1)}px)`;
        if (!dialog.classList.contains("quick-score-drawer") && !dialog.classList.contains("detail-drawer")) {
          dialog.style.opacity = "0";
        }
        window.setTimeout(() => {
          triggerClose(dialog);
          window.setTimeout(() => clearInlineStyles(dialog), 220);
        }, 120);
      } else {
        dialog.style.transition = "transform 180ms ease-out, opacity 180ms ease-out";
        dialog.style.transform = "translateX(0)";
        dialog.style.removeProperty("opacity");
        window.setTimeout(() => clearInlineStyles(dialog), 200);
      }
    }

    root.addEventListener("touchstart", (event) => {
      if (event.touches.length !== 1) { finish(true); return; }
      const touch = event.touches[0];
      start(touch.clientX, touch.clientY, event.target, event.timeStamp);
    }, { passive: true, capture: true });

    root.addEventListener("touchmove", (event) => {
      if (!active || event.touches.length !== 1) return;
      const touch = event.touches[0];
      move(touch.clientX, touch.clientY, event.timeStamp, () => {
        if (event.cancelable) event.preventDefault();
      });
    }, { passive: false, capture: true });

    root.addEventListener("touchend", () => finish(false), { passive: true, capture: true });
    root.addEventListener("touchcancel", () => finish(true), { passive: true, capture: true });

    // Mouse/pen support for desktop browsers without breaking clicks or text selection.
    root.addEventListener("pointerdown", (event) => {
      if (event.pointerType === "touch" || event.button !== 0) return;
      start(event.clientX, event.clientY, event.target, event.timeStamp, event.pointerId);
    }, { passive: true, capture: true });

    root.addEventListener("pointermove", (event) => {
      if (!active || active.pointerId !== event.pointerId) return;
      move(event.clientX, event.clientY, event.timeStamp, null);
    }, { passive: true, capture: true });

    root.addEventListener("pointerup", (event) => {
      if (active && active.pointerId === event.pointerId) finish(false);
    }, { passive: true, capture: true });

    root.addEventListener("pointercancel", (event) => {
      if (active && active.pointerId === event.pointerId) finish(true);
    }, { passive: true, capture: true });

    return { dismissDirection, isInteractiveScrollConflict };
  }

  const controller = createController(document);
  window.DrawerGestures = { dismissDirection, isInteractiveScrollConflict, createController, _controller: controller };
})();
