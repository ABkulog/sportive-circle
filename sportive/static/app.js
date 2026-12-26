// Small helpers used on many pages. Pages describe what they want with data-* attributes
// (no inline JavaScript), so names and messages that people type can never run as code.
(function () {
  // form.requestSubmit() needs Safari 16+. Older iPhones get the same result by hand: run the
  // page's submit handlers (like the confirm below), and send only if none of them said no.
  function submitForm(form) {
    if (form.requestSubmit) return form.requestSubmit();
    if (form.dispatchEvent(new Event("submit", { cancelable: true }))) form.submit();
  }

  // <form data-confirm="Leave the club?">: ask first. The text is plain data, so an apostrophe
  // in a name ("O'Brien") can't break it.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    const message = form.dataset && form.dataset.confirm;
    if (message && !window.confirm(message)) { event.preventDefault(); return; }
    if (event.defaultPrevented) return;  // sent another way (e.g. a chat sends in the background)
    // A double tap shouldn't post twice: lock the buttons of a form that's already sending
    // (GET forms like search and filters are harmless, so they stay free).
    if (form.method === "post") {
      if (form.dataset.sending) { event.preventDefault(); return; }
      form.dataset.sending = "1";
      setTimeout(() => form.querySelectorAll("button").forEach((button) => { button.disabled = true; }));
    }
  });
  // <p data-reload-in="600">: reload when a held spot frees up (a few seconds late, so it's really free),
  // so a full-for-now game turns joinable without anyone having to keep tapping.
  document.querySelectorAll("[data-reload-in]").forEach((element) => {
    const seconds = Number(element.dataset.reloadIn);
    if (!(seconds >= 0 && seconds < 3600)) return;
    element.setAttribute("role", "status");
    setTimeout(() => {
      // Someone moving through the page with a keyboard or screen reader would be thrown back to the top by a
      // reload: tell them instead, with a link to check.
      const busy = document.activeElement && document.activeElement !== document.body;
      if (!busy) { location.reload(); return; }
      const again = document.createElement("a");
      again.href = location.href;
      again.textContent = "A spot may be open now. Check again";
      element.replaceChildren(again);
    }, (seconds + 3) * 1000);
  });
  // <input data-filter-list="#id">: as you type, hide the [data-filter-name] items in #id whose name doesn't
  // match (any word of the name starting with what's typed), plus sections left empty.
  document.querySelectorAll("input[data-filter-list]").forEach((input) => {
    const list = document.querySelector(input.dataset.filterList);
    if (!list) return;
    const items = Array.from(list.querySelectorAll("[data-filter-name]"));
    const empty = list.querySelector("[data-filter-empty]");
    // Accents and capitals don't matter ("jose" finds "José"), the same as the searches on the server.
    const words = (text) => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim()
      .split(/\s+/).filter(Boolean);
    const filter = () => {
      const typed = words(input.value);
      let shown = 0;
      items.forEach((item) => {
        const name = words(item.dataset.filterName);
        const match = typed.every((t) => name.some((n) => n.startsWith(t)));
        item.hidden = !match;
        if (match) shown += 1;
      });
      list.querySelectorAll("[data-filter-group]").forEach((group) => {
        group.hidden = !group.querySelector("[data-filter-name]:not([hidden])");
      });
      if (empty) empty.hidden = shown > 0 || !typed.length;
    };
    input.addEventListener("input", filter);
    filter();
  });
  // Coming back with the Back button shows the page from memory: unlock its forms again.
  window.addEventListener("pageshow", () => {
    document.querySelectorAll("form[data-sending]").forEach((form) => {
      delete form.dataset.sending;
      form.querySelectorAll("button").forEach((button) => { button.disabled = false; });
    });
  });

  // <a data-back>: "Back" goes to the page you were on before this one (Home, My events, the bell...).
  // Pages that belong to this one, like a game's chat or edit page, don't count: coming back from the
  // chat and tapping Back takes you out of the game, never into the chat again. The link's own href is
  // the fallback (e.g. the page was opened from a shared link).
  document.querySelectorAll("a[data-back]").forEach((link) => {
    const here = location.pathname.replace(/\/$/, "");
    const key = `sc-back:${here}`;
    let from = null;
    try {
      const referrer = new URL(document.referrer);
      if (referrer.origin === location.origin) from = referrer;
    } catch (e) { /* no referrer */ }
    const inside = from && (from.pathname === here || from.pathname.startsWith(`${here}/`));
    const outside = from && !inside ? from.pathname + from.search : null;
    try {
      if (outside) sessionStorage.setItem(key, outside);
      // Coming back from one of this page's own pages (its chat, its edit page): go where we came from before.
      // Opened from nowhere (a typed or shared link): the link's own place, never an old leftover.
      const saved = outside || (inside ? sessionStorage.getItem(key) : null);
      if (!from) sessionStorage.removeItem(key);
      if (saved) goBackTo(link, saved);
    } catch (e) {
      if (outside) goBackTo(link, outside);  // storage blocked: the page right before still works
    }
  });
  // "← Profile" must never lead somewhere else: if Back goes to another page, it just says "Back".
  function goBackTo(link, path) {
    const labelled = new URL(link.href, location.href);
    const target = new URL(path, location.href);
    if (target.pathname !== labelled.pathname) link.textContent = "← Back";
    link.href = path;
  }

  // <form data-dialog="id">: show that <dialog> first (e.g. "No problem!" after "Add later"); its
  // button sends the form. Without JavaScript the form just sends right away.
  document.querySelectorAll("form[data-dialog]").forEach((form) => {
    const dialog = document.getElementById(form.dataset.dialog);
    if (!dialog || typeof dialog.showModal !== "function") return;
    form.addEventListener("submit", (event) => {
      if (form.dataset.dialogShown) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      dialog.showModal();
    }, true);
    dialog.querySelectorAll("[data-dialog-continue]").forEach((button) => {
      button.addEventListener("click", () => { form.dataset.dialogShown = "1"; dialog.close(); submitForm(form); });
    });
  });

  // <button data-countdown="42" data-countdown-text="Resend code in {s}s">: disabled and counting down,
  // then usable. (The server checks the same wait.)
  document.querySelectorAll("button[data-countdown]").forEach((button) => {
    let left = parseInt(button.dataset.countdown, 10) || 0;
    if (left <= 0) return;
    const label = button.textContent;
    const tick = () => {
      if (left <= 0) { button.disabled = false; button.textContent = label; return; }
      button.disabled = true;
      button.textContent = button.dataset.countdownText.replace("{s}", left);
      left -= 1;
      setTimeout(tick, 1000);
    };
    tick();
  });

  // <select data-autosubmit>: filters apply as soon as you pick something.
  document.addEventListener("change", (event) => {
    const field = event.target;
    if (field.matches && field.matches("[data-autosubmit]") && field.form) submitForm(field.form);
  });

  // <p data-expand>: long text is clamped to a few lines; tap to read it all.
  document.querySelectorAll("[data-expand]").forEach((box) => {
    box.tabIndex = 0;
    box.setAttribute("role", "button");
    box.setAttribute("aria-expanded", "false");
    const toggle = () => box.setAttribute("aria-expanded", box.classList.toggle("is-open") ? "true" : "false");
    box.addEventListener("click", toggle);
    box.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); toggle(); }
    });
  });

  // One-time tips (like "New here?"): hidden for good once dismissed on this device.
  document.querySelectorAll("[data-tip]").forEach((tip) => {
    const key = `sc-tip-${tip.dataset.tip}`;
    let seen = false;
    try { seen = localStorage.getItem(key) === "1"; } catch (e) { /* private mode: just show it */ }
    if (!seen) tip.hidden = false;
    const close = tip.querySelector("[data-tip-close]");
    if (close) close.addEventListener("click", () => {
      tip.hidden = true;
      try { localStorage.setItem(key, "1"); } catch (e) { /* not saved; fine */ }
    });
  });

  // Share: the phone's share sheet (GroupMe, iMessage, Instagram...), or copy the link on a laptop.
  // data-share-text (e.g. a private game's invite with its password) is sent along with the link.
  document.querySelectorAll("[data-share-url]").forEach((button) => {
    const label = button.querySelector("[data-share-label]");
    const original = label ? label.textContent : "";
    button.addEventListener("click", async () => {
      const url = button.dataset.shareUrl;
      const title = button.dataset.shareTitle || document.title;
      const text = button.dataset.shareText || `${title} on Sportive Circle`;
      if (navigator.share) {
        try { await navigator.share({ title, text, url }); } catch (e) { /* closed */ }
        return;
      }
      const copy = button.dataset.shareText ? `${text}\n${url}` : url;
      try {
        await navigator.clipboard.writeText(copy);
        if (label) {
          label.textContent = "Copied!";
          setTimeout(() => { label.textContent = original; }, 2000);
        }
      } catch (e) {
        window.prompt("Copy this:", copy);
      }
    });
  });

  // <button data-copy="text">: copy it (e.g. a club roster's emails), then say "Copied!".
  document.querySelectorAll("[data-copy]").forEach((button) => {
    const label = button.querySelector("[data-copy-label]") || button;
    const original = label.textContent;
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(button.dataset.copy);
        label.textContent = "Copied!";
        setTimeout(() => { label.textContent = original; }, 2000);
      } catch (e) {
        window.prompt("Copy this:", button.dataset.copy);
      }
    });
  });

  // Look (light / dark / match my phone): try it right away, before saving.
  document.querySelectorAll("input[data-theme-choice]").forEach((radio) => {
    radio.addEventListener("change", () => { document.documentElement.dataset.theme = radio.value; });
  });

  // <button data-story>: a club's Instagram story (1080×1920). Nobody can scan a QR code on their own screen, and a
  // website can't put Instagram's link sticker on a story (only Meta-approved apps can), so: the picture is the club
  // with a "Tap the link to join 👇" spot, the tap copies the club's link, and a tip says where to paste it
  // (sticker button → Link → paste). The picture is drawn when the page opens, so the tap goes straight to the
  // phone's share menu (Instagram → Story); phones only open it right after a tap. Laptops save the picture instead.
  document.querySelectorAll("[data-story]").forEach((button) => {
    const load = (src) => new Promise((resolve) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => resolve(null);
      img.src = src;
    });
    const wrap = (ctx, text, maxWidth) => {
      const lines = [];
      let line = "";
      text.split(" ").forEach((word) => {
        const next = line ? line + " " + word : word;
        if (ctx.measureText(next).width > maxWidth && line) { lines.push(line); line = word; } else { line = next; }
      });
      if (line) lines.push(line);
      return lines.slice(0, 3);
    };
    const draw = async () => {
      const logo = button.dataset.storyLogo ? await load(button.dataset.storyLogo) : null;
      const canvas = document.createElement("canvas");
      canvas.width = 1080; canvas.height = 1920;
      const ctx = canvas.getContext("2d");
      const font = getComputedStyle(document.body).fontFamily;
      ctx.fillStyle = "#4b2e83"; ctx.fillRect(0, 0, 1080, 1920);
      ctx.font = `800 76px ${font}`;
      const lines = wrap(ctx, button.dataset.story, 820);
      const cardEnd = 900 + lines.length * 90 + 120;   // the card: logo, headline, the short link
      ctx.textBaseline = "alphabetic";
      ctx.font = `800 64px ${font}`;                     // the wordmark: Sportive white, Circle gold
      const left = ctx.measureText("Sportive").width, right = ctx.measureText("Circle").width;
      ctx.textAlign = "left";
      ctx.fillStyle = "#ffffff"; ctx.fillText("Sportive", 540 - (left + right) / 2, 300);
      ctx.fillStyle = "#b7a57a"; ctx.fillText("Circle", 540 - (left + right) / 2 + left, 300);
      ctx.textAlign = "center";
      ctx.fillStyle = "#ffffff";
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(80, 420, 920, cardEnd - 420, 48); else ctx.rect(80, 420, 920, cardEnd - 420);
      ctx.fill();
      ctx.save(); ctx.beginPath(); ctx.arc(540, 640, 140, 0, Math.PI * 2); ctx.clip();
      if (logo) { ctx.drawImage(logo, 400, 500, 280, 280); } else {
        ctx.fillStyle = "#e8e3d3"; ctx.fillRect(400, 500, 280, 280);
        ctx.font = `150px ${font}`; ctx.textBaseline = "middle"; ctx.fillText(button.dataset.storyEmoji || "", 540, 648);
        ctx.textBaseline = "alphabetic";
      }
      ctx.restore();
      ctx.fillStyle = "#111111"; ctx.font = `800 76px ${font}`;
      lines.forEach((line, n) => ctx.fillText(line, 540, 940 + n * 90));
      ctx.fillStyle = "#4b2e83"; ctx.font = `800 52px ${font}`;  // the club's short link, big enough to read and type
      ctx.fillText(button.dataset.storyLink, 540, 940 + lines.length * 90 + 20);
      ctx.fillStyle = "#ffffff"; ctx.font = `800 60px ${font}`;  // where the link sticker goes
      ctx.fillText("Tap the link to join ↓", 540, cardEnd + 190);
      return new Promise((resolve) => canvas.toBlob((blob) => resolve(blob), "image/png"));
    };
    const tip = document.querySelector("[data-story-tip]");
    let file = null;
    draw().then((blob) => { if (blob) file = new File([blob], button.dataset.storyFile, { type: "image/png" }); });
    button.addEventListener("click", async () => {
      if (!file) return;
      // The link goes on the clipboard first (not awaited: the share menu must open in this same tap).
      if (navigator.clipboard) navigator.clipboard.writeText(button.dataset.storyUrl).catch(() => {});
      if (tip) tip.hidden = false;
      if (navigator.canShare && navigator.canShare({ files: [file] })) {
        try { await navigator.share({ files: [file] }); } catch (e) { /* closed the share menu */ }
        return;
      }
      const a = document.createElement("a");
      a.href = URL.createObjectURL(file); a.download = file.name;
      document.body.append(a); a.click(); a.remove();
    });
  });

  // <button data-print>: print the page (e.g. a club's QR code for a flyer).
  document.querySelectorAll("[data-print]").forEach((button) => button.addEventListener("click", () => window.print()));

  // Badge locker: once the showcase is full, the other checkboxes wait until you uncheck one.
  const picks = [...document.querySelectorAll(".showcase-pick")];
  const count = document.getElementById("picked-count");
  if (picks.length && count) {
    const slots = parseInt(count.dataset.slots, 10) || 3;
    const update = () => {
      const checked = picks.filter((box) => box.checked).length;
      count.textContent = checked;
      picks.forEach((box) => { box.disabled = !box.checked && checked >= slots; });
    };
    picks.forEach((box) => box.addEventListener("change", update));
    update();
  }

  // Profile picture: show the chosen photo right away (the server crops it to a square when you save).
  const photoInput = document.getElementById("photo-input");
  const photoPreview = document.getElementById("photo-preview");
  if (photoInput && photoPreview) {
    let previewUrl = null;
    photoInput.addEventListener("change", () => {
      const file = photoInput.files[0];
      if (!file) return;
      if (previewUrl) URL.revokeObjectURL(previewUrl);  // the last pick's copy isn't needed anymore
      previewUrl = URL.createObjectURL(file);
      const image = new Image();
      image.src = previewUrl;
      image.alt = "";
      image.className = "avatar-img";
      image.style.setProperty("--size", "150px");
      photoPreview.replaceChildren(image);
    });
  }

  // The "Help?" bubble: shown until someone taps its ×, then hidden on this device for good.
  const helpBubble = document.querySelector("[data-help-bubble]");
  if (helpBubble) {
    let closed = false;
    try { closed = localStorage.getItem("helpBubbleClosed") === "1"; } catch (error) { /* private mode */ }
    // Forms (edit profile, create a game...) keep their Save/Next button uncovered.
    if (document.querySelector("main .form-card, main form.form")) closed = true;
    helpBubble.hidden = closed;
    document.body.classList.toggle("has-help", !closed);  // room at the bottom so it never covers the last item
    helpBubble.querySelector("[data-help-close]").addEventListener("click", () => {
      helpBubble.hidden = true;
      document.body.classList.remove("has-help");
      try { localStorage.setItem("helpBubbleClosed", "1"); } catch (error) { /* private mode */ }
    });
  }

  // Putting the app on the home screen. Android/Chrome gets a one-tap Add (the browser's install prompt);
  // iPhone Safari gets the two steps (Apple only lets the person do it). Never once it runs from the home screen,
  // nor in browsers that can't (laptops, Instagram/Snapchat's). × hides the card; it comes back once after a week.
  const ua = navigator.userAgent;
  const iPadOS = /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;  // iPads say "Mac" in Safari
  const iosSafari = (/iPhone|iPad|iPod/.test(ua) || iPadOS) && /Safari/.test(ua)
    && !/CriOS|FxiOS|EdgiOS|Instagram|FBAN|FBAV|Snapchat/.test(ua);
  const androidChrome = /Android/.test(ua) && /Chrome\//.test(ua) && !/; wv\)|Instagram|FBAN|FBAV|Snapchat/.test(ua);
  const installed = navigator.standalone || window.matchMedia("(display-mode: standalone)").matches;
  let installPrompt = null;
  const installListeners = [];
  window.addEventListener("beforeinstallprompt", (event) => {  // Chrome says it can be installed
    event.preventDefault();
    installPrompt = event;
    installListeners.forEach((listener) => listener());
  });
  const install = async () => {
    if (!installPrompt) return false;
    installPrompt.prompt();
    const choice = await installPrompt.userChoice;
    installPrompt = null;
    return choice.outcome === "accepted";
  };
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (error) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (error) { /* private mode */ } },
  };
  const WEEK = 7 * 24 * 60 * 60 * 1000;

  const installTip = document.querySelector("[data-install-tip]");
  if (installTip && !installed) {
    const closes = Number(store.get("installTipCloses") || (store.get("installTipClosed") === "1" ? 1 : 0));
    const closedAt = Number(store.get("installTipClosedAt") || 0);
    const allowed = closes === 0 || (closes === 1 && Date.now() - closedAt > WEEK);
    const show = (part) => {
      if (!allowed) return;
      installTip.querySelector(`[data-install-${part}]`).hidden = false;
      installTip.hidden = false;
    };
    if (iosSafari) show("ios");
    const offerAndroid = () => { installTip.querySelector("[data-install-button]").hidden = false; show("android"); };
    if (installPrompt) offerAndroid(); else installListeners.push(offerAndroid);
    installTip.querySelector("[data-install-button]").addEventListener("click", async () => {
      if (await install()) installTip.hidden = true;
    });
    installTip.querySelector("[data-install-close]").addEventListener("click", () => {
      installTip.hidden = true;
      store.set("installTipCloses", String(closes + 1));
      store.set("installTipClosedAt", String(Date.now()));
    });
    // Back to this page from the history: the browser's install offer isn't carried over, so hide the button.
    window.addEventListener("pageshow", (event) => {
      if (event.persisted && !installPrompt) installTip.querySelector("[data-install-button]").hidden = true;
    });
  }
  window.addEventListener("appinstalled", () => {
    if (installTip) installTip.hidden = true;
    store.set("installTipCloses", "2");
  });

  // "You're in!" (right after sign-up): the steps for this phone, or straight on where it can't be done.
  const welcome = document.querySelector("[data-welcome]");
  if (welcome) {
    const next = welcome.dataset.next || "/";
    const addButton = welcome.querySelector("[data-welcome-add]");
    const offerAndroid = () => { addButton.hidden = false; };
    if (installed) {
      location.replace(next);
    } else if (iosSafari) {
      welcome.querySelector("[data-welcome-ios]").hidden = false;
    } else if (installPrompt) {
      offerAndroid();
    } else if (androidChrome) {
      // Chrome may take a while to offer its one-tap install: show its menu steps now, the button when it comes.
      welcome.querySelector("[data-welcome-android]").hidden = false;
      installListeners.push(() => { welcome.querySelector("[data-welcome-android]").hidden = true; offerAndroid(); });
    } else {
      installListeners.push(offerAndroid);
      setTimeout(() => { if (addButton.hidden) location.replace(next); }, 1500);  // nothing to offer here
    }
    addButton.addEventListener("click", async () => {
      if (await install()) location.replace(next);
    });
    // "Maybe later" counts as closing the home-screen card: it doesn't pop up again on the very next page.
    const later = welcome.querySelector("[data-welcome-later]");
    if (later) later.addEventListener("click", () => {
      const closes = Number(store.get("installTipCloses") || 0);
      store.set("installTipCloses", String(Math.max(closes, 1)));
      store.set("installTipClosedAt", String(Date.now()));
    });
  }

  // "⋯" menus (<details class="more-menu">, and a chat message's ⋯): Esc closes the open one and puts focus
  // back on its button.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const open = document.querySelector("details.more-menu[open], details.chat-more[open]");
    if (!open) return;
    open.open = false;
    open.querySelector("summary").focus();
  });

  // <form data-autosave>: each switch saves the moment it's flipped, in the background (no reload, no jump
  // back to the top). If that fails, the form is sent the normal way.
  // No connection: it says so and puts the switch back, instead of swapping the page for the browser's
  // "No internet" page. Saves go one at a time, in order, so two quick flips can't land the wrong way round.
  document.querySelectorAll("form[data-autosave]").forEach((form) => {
    const status = (form.closest(".card") || form).querySelector("[data-autosave-status]");
    let queue = Promise.resolve();
    form.addEventListener("change", (event) => {
      const changed = event.target;
      const before = changed.type === "checkbox" ? !changed.checked : null;
      const body = new FormData(form);
      if (status) status.textContent = "Saving…";
      queue = queue.then(async () => {
        let response;
        try {
          response = await fetch(form.action || location.href, { method: "POST", body, credentials: "same-origin" });
        } catch (error) {  // offline or the connection dropped
          if (before !== null) changed.checked = before;
          if (status) status.textContent = "Couldn't save. Check your connection and try again.";
          return;
        }
        // Logged out meanwhile (the log-in page answers) or the server said no: send it the normal way, which
        // shows the real reason (log in, or "your form expired").
        if (!response.ok || new URL(response.url).pathname.startsWith("/login")) { form.submit(); return; }
        if (status) status.textContent = "Saved";
        // data-autosave-refresh="id id": parts of the page this setting changes, taken from the page the server sent back
        if (form.dataset.autosaveRefresh) {
          const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
          form.dataset.autosaveRefresh.split(" ").forEach((id) => {
            const now = document.getElementById(id), then = fresh.getElementById(id);
            if (now && then) now.textContent = then.textContent.trim();
          });
        }
      });
    });
  });

  // Profile pictures: no right-click / long-press menu (so no "Save image"); see style.css for iPhones.
  document.addEventListener("contextmenu", (event) => {
    if (event.target.closest(".avatar-img, .chat-avatar, .photo-lightbox, .lightbox.is-avatar")) event.preventDefault();
  });

  // data-zoom="dialog-id": a profile photo opens big; a tap anywhere (or Esc) closes it again. (The second tap
  // of a double tap doesn't count, so a double tap opens it too.) On your own profile (data-zoom-double) a
  // single tap still goes to "change photo" and a double tap shows it big.
  document.querySelectorAll("[data-zoom]").forEach((trigger) => {
    const dialog = document.getElementById(trigger.dataset.zoom);
    if (!dialog || typeof dialog.showModal !== "function") return;
    let openedAt = 0, pending = null;
    const open = () => { openedAt = Date.now(); dialog.showModal(); };
    trigger.addEventListener("click", (event) => {
      if (!("zoomDouble" in trigger.dataset)) { open(); return; }
      event.preventDefault();
      if (pending) { clearTimeout(pending); pending = null; open(); return; }
      pending = setTimeout(() => { pending = null; location.href = trigger.href; }, 280);
    });
    dialog.addEventListener("click", () => { if (Date.now() - openedAt > 400) dialog.close(); });
  });

  // Pull down at the top of a page to refresh it (phones). Not while typing, not with unsaved changes in a
  // form, not inside something that scrolls by itself (a chat), and not while a pop-up is open. Pages with their own
  // (data-pull-refresh: the feed, My clubs, below) use only theirs, so one pill shows, not two.
  if (window.matchMedia("(pointer: coarse)").matches && !document.querySelector("[data-pull-refresh]")) {
    const PULL = 70;  // how far to pull (px) before letting go refreshes
    let startY = null, pulled = 0, dirty = false;
    const hint = document.createElement("div");
    hint.className = "pull-refresh";
    hint.setAttribute("aria-hidden", "true");
    hint.innerHTML = '<span class="pull-arrow">↓</span><span class="pull-text">Pull to refresh</span>';
    document.body.append(hint);
    document.addEventListener("input", (event) => { if (event.target.closest("form")) dirty = true; });
    document.addEventListener("submit", () => { dirty = false; });
    const scrollsItself = (element) => {
      for (let el = element; el && el !== document.body; el = el.parentElement) {
        if (el.scrollTop > 0) return true;
        const overflow = getComputedStyle(el).overflowY;
        if ((overflow === "auto" || overflow === "scroll") && el.scrollHeight > el.clientHeight) return true;
      }
      return false;
    };
    document.addEventListener("touchstart", (event) => {
      const target = event.target;
      startY = null;
      if (window.scrollY > 0 || dirty || document.querySelector("dialog[open]") || event.touches.length > 1) return;
      if (target.closest("input, textarea, select, [contenteditable]") || scrollsItself(target)) return;
      startY = event.touches[0].clientY;
      pulled = 0;
    }, { passive: true });
    document.addEventListener("touchmove", (event) => {
      if (startY === null) return;
      pulled = Math.max(0, event.touches[0].clientY - startY);
      if (pulled > 0 && window.scrollY <= 0) {
        const shown = Math.min(pulled * 0.5, PULL);
        hint.style.transform = `translate(-50%, ${shown}px)`;
        hint.classList.add("is-pulling");
        hint.classList.toggle("is-ready", pulled > PULL * 1.4);
        hint.querySelector(".pull-text").textContent = pulled > PULL * 1.4 ? "Release to refresh" : "Pull to refresh";
      }
    }, { passive: true });
    document.addEventListener("touchend", () => {
      if (startY === null) return;
      startY = null;
      if (pulled > PULL * 1.4) {
        hint.classList.add("is-refreshing");
        hint.querySelector(".pull-text").textContent = "Refreshing…";
        location.reload();
      } else {
        hint.classList.remove("is-pulling", "is-ready");
        hint.style.transform = "";
      }
    });
  }

  // The bell rings when there's something new: when you open the app, refresh, or a new notification came in
  // since the last page (not on every page you tap through). The number pops in after the ring.
  const bells = [...document.querySelectorAll(".bell-link")];
  if (bells.length) {
    const badge = bells.map((bell) => bell.querySelector(".count-dot")).find(Boolean);
    const count = badge ? parseInt(badge.textContent, 10) || 0 : 0;
    const nav = performance.getEntriesByType && performance.getEntriesByType("navigation")[0];
    let last = null;
    try { last = sessionStorage.getItem("sc-bell"); sessionStorage.setItem("sc-bell", String(count)); } catch (e) { /* blocked */ }
    const fresh = last === null || (nav && nav.type === "reload") || count > parseInt(last, 10);
    if (count > 0 && fresh && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      bells.forEach((bell) => {
        bell.classList.add("is-ringing");
        setTimeout(() => bell.classList.remove("is-ringing"), 1500);
      });
    }
  }

  // Phone boxes: dashes appear as you type (206-555-0142 for +1 numbers; other countries in groups).
  document.querySelectorAll("input[data-phone]").forEach((input) => {
    const picker = input.closest(".phone-row") && input.closest(".phone-row").querySelector("[data-phone-country]");
    const format = () => {
      if (input.value.trim().startsWith("+")) return;  // a full international number: leave it as typed
      const us = !picker || picker.selectedOptions[0].dataset.dial === "1";
      let digits = input.value.replace(/\D/g, "");
      if (us && digits.length === 11 && digits.startsWith("1")) digits = digits.slice(1);
      if (us) digits = digits.slice(0, 10);
      const parts = us ? [digits.slice(0, 3), digits.slice(3, 6), digits.slice(6)]
        : (() => { const head = digits.slice(0, -4), groups = [];
                   for (let i = 0; i < head.length; i += 3) groups.push(head.slice(i, i + 3));
                   if (groups.length > 1 && groups[groups.length - 1].length === 1) groups.splice(-2, 2, groups.slice(-2).join(""));
                   return digits.length > 4 ? [...groups, digits.slice(-4)] : [digits]; })();
      input.value = parts.filter(Boolean).join("-");
    };
    input.addEventListener("input", format);
    if (picker) picker.addEventListener("change", format);
  });

  // Every password box gets an eye button to peek at what you typed (tap again to hide it).
  const EYE = '<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor"' +
    ' stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7' +
    'S2 12 2 12z"/><circle cx="12" cy="12" r="3"/><path class="eye-slash" d="M4 4l16 16"/></svg>';
  document.querySelectorAll('input[type="password"]').forEach((input) => {
    const wrap = document.createElement("span");
    wrap.className = "password-wrap";
    input.replaceWith(wrap);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "peek";
    button.innerHTML = EYE;  // our own fixed icon, never text someone typed
    button.setAttribute("aria-label", "Show password");
    button.setAttribute("aria-pressed", "false");
    button.addEventListener("click", () => {
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      button.setAttribute("aria-pressed", String(show));
      button.setAttribute("aria-label", show ? "Hide password" : "Show password");
      input.focus();
    });
    wrap.append(input, button);
  });
  // Hide them again before sending, so the browser offers to save it as a password as usual.
  document.addEventListener("submit", (event) => {
    event.target.querySelectorAll(".password-wrap input").forEach((input) => { input.type = "password"; });
  }, true);

  // <input type="file" data-max-files="10">: say how many photos are picked, and stop at the limit
  // (the server checks too). The count shows in the form's [data-picked] line.
  document.addEventListener("change", (event) => {
    const input = event.target;
    if (!input.matches || !input.matches("input[type=file][data-max-files]")) return;
    const max = Number(input.dataset.maxFiles);
    const line = input.form && input.form.querySelector("[data-picked]");
    if (input.files.length > max) {
      alert(`You can add up to ${max} photos to a post.`);
      input.value = "";
    }
    if (line) {
      const count = input.files.length;
      line.hidden = count === 0;
      line.textContent = count === 1 ? "1 photo added" : `${count} photos added`;
    }
  });

  // <input type="file" data-max-seconds="60">: a video longer than that is refused before it's uploaded
  // (the server checks too), and the form's [data-picked] line says how long it is.
  document.addEventListener("change", (event) => {
    const input = event.target;
    if (!input.matches || !input.matches("input[type=file][data-max-seconds]") || !input.files.length) return;
    const max = Number(input.dataset.maxSeconds);
    const line = input.form && input.form.querySelector("[data-picked]");
    const maxMb = Number(input.dataset.maxMb) || 0;
    if (maxMb && input.files[0].size > maxMb * 1024 * 1024) {  // too big to send: say so now, not after uploading
      alert(`Videos can be up to ${maxMb} MB. This one is ${Math.round(input.files[0].size / 1048576)} MB: try a shorter clip.`);
      input.value = "";
      if (line) line.hidden = true;
      showPicked(input);
      return;
    }
    const probe = document.createElement("video");
    probe.preload = "metadata";
    const url = URL.createObjectURL(input.files[0]);
    probe.addEventListener("loadedmetadata", () => {
      URL.revokeObjectURL(url);
      const seconds = Math.round(probe.duration);
      if (probe.duration > max + 0.5) {
        alert(`Videos can be up to 1 minute. This one is ${seconds} seconds: trim it first.`);
        input.value = "";
        if (line) line.hidden = true;
        return;
      }
      if (line) {
        line.hidden = false;
        line.textContent = `Video added (${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")})`;
      }
      showPicked(input);
    });
    probe.addEventListener("error", () => { URL.revokeObjectURL(url); showPicked(input); });  // the server will say what's wrong
    probe.src = url;
  });
  // The video you picked shows in the post box right away (tap it to play), with 🔊 at its bottom right to post it
  // without sound, and × to take it off.
  const showPicked = (input) => {
    const box = input.form && input.form.querySelector("[data-video-preview]");
    if (!box) return;
    const video = box.querySelector("video");
    if (video.dataset.blob) URL.revokeObjectURL(video.dataset.blob);
    if (!input.files.length) { box.hidden = true; video.removeAttribute("src"); delete video.dataset.blob; return; }
    video.dataset.blob = URL.createObjectURL(input.files[0]);
    video.src = video.dataset.blob + "#t=0.1";  // iPhones then show its first frame instead of a black box
    video.muted = box.querySelector("[data-video-muted]").value === "1";
    box.hidden = false;
  };
  document.addEventListener("click", (event) => {
    const box = event.target.closest && event.target.closest("[data-video-preview]");
    if (!box) return;
    const video = box.querySelector("video");
    const muted = box.querySelector("[data-video-muted]");
    const sound = box.querySelector("[data-video-sound]");
    if (event.target.closest("[data-video-sound]")) {
      const off = muted.value !== "1";
      muted.value = off ? "1" : "";
      video.muted = off;
      sound.textContent = off ? "🔇" : "🔊";
      sound.setAttribute("aria-pressed", String(off));
      sound.setAttribute("aria-label", off ? "Turn the sound on" : "Turn the sound off");
    } else if (event.target.closest("[data-video-remove]")) {
      const input = box.closest("form").querySelector("input[type=file][data-max-seconds]");
      input.value = "";
      const line = box.closest("form").querySelector("[data-picked]");
      if (line) line.hidden = true;
      video.pause();
      showPicked(input);
    } else if (event.target === video) {
      if (video.paused) video.play(); else video.pause();
    }
  });

  // The feed's post box is one line until you tap into it; then the sport, photos, video and plan open up.
  // (Without JavaScript it's simply all open.) The line under the sport says who will see the post.
  document.querySelectorAll("[data-composer]").forEach((form) => {
    // The post box lives in the sheet the ＋ button opens (like Instagram's create): always the full form.
    const sheet = form.closest(".post-sheet");
    form.classList.add("is-open");
    const open = () => {
      if (!sheet) return;
      sheet.classList.add("is-open");
      document.body.classList.add("sheet-open");
      setTimeout(() => form.querySelector("textarea")?.focus(), 60);
    };
    const close = () => {
      if (!sheet) return;
      sheet.classList.remove("is-open");
      document.body.classList.remove("sheet-open");
      if (location.hash === "#post") history.replaceState(null, "", location.pathname + location.search);
    };
    form.closePostSheet = close;
    document.querySelectorAll("[data-open-post]").forEach((button) => button.addEventListener("click", (event) => {
      event.preventDefault();
      open();
    }));
    sheet?.querySelector("[data-close-post]")?.addEventListener("click", (event) => { event.preventDefault(); close(); });
    sheet?.addEventListener("click", (event) => { if (event.target === sheet) close(); });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && sheet?.classList.contains("is-open")) close();
    });
    const pick = form.querySelector("[data-sport-pick]");
    const hint = form.querySelector("[data-sport-hint]");
    const say = () => {
      const option = pick.options[pick.selectedIndex];
      if (!pick.value) { hint.textContent = "Pick a sport: everyone who plays it sees your post."; return; }
      const name = option.textContent.split(" / ")[0];
      hint.textContent = `#${name.toLowerCase().replace(/\s+/g, "")}: everyone who plays ${name} sees it, and it's in the ${name} channel.`;
    };
    if (pick && hint) { pick.addEventListener("change", say); say(); }
    // 🏀 Plan a game under the one-line box: open it with "Make it a plan" ticked
    form.querySelector("[data-open-plan]")?.addEventListener("click", () => {
      open();
      const plan = form.querySelector('input[name="plan"]');
      if (plan) { plan.checked = true; plan.dispatchEvent(new Event("change", { bubbles: true })); }
      form.querySelector("textarea")?.focus();
    });
    // Create → Post (/feed#post): open the post box ready to type
    if (location.hash === "#post") { open(); form.querySelector("textarea")?.focus(); }
  });

  // @ in a post, like Instagram: type @ and people and clubs pop up under the text (your friends and clubs first,
  // then whoever matches as you type). Tapping one writes "@Name " into the post and remembers who it is (a hidden
  // tag_user / tag_club field), so the post links to them and they're told.
  document.querySelectorAll("textarea[data-mention-url]").forEach((box) => {
    const form = box.form;
    const list = document.createElement("ul");
    list.className = "mention-list";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    (box.closest(".composer-top") || box.parentElement).append(list);  // a dropdown over what's below (style.css)
    const fields = document.createElement("div");
    fields.hidden = true;
    fields.dataset.mentionFields = "";
    form.append(fields);
    const max = parseInt(box.dataset.mentionMax, 10) || 10;
    let timer = null;
    let asked = 0;
    let active = -1;
    let at = -1;
    const query = () => {  // what's typed after the @ the cursor is in, or null
      const before = box.value.slice(0, box.selectionStart);
      const found = before.match(/(^|\s)@([^@\n]{0,30})$/);
      if (!found || found[2].split(" ").length > 3) return null;
      at = before.length - found[2].length - 1;
      return found[2];
    };
    const close = () => { list.hidden = true; active = -1; };
    const mark = () => [...list.querySelectorAll("button")].forEach((button, n) => button.classList.toggle("is-active", n === active));
    const pick = (tag) => {
      const text = `@${tag.name} `;
      box.value = box.value.slice(0, at) + text + box.value.slice(box.selectionStart);
      const caret = at + text.length;
      box.focus();
      box.setSelectionRange(caret, caret);
      const name = `tag_${tag.kind}`;
      if (![...fields.children].some((field) => field.name === name && field.value === String(tag.id)) && fields.children.length < max) {
        const field = document.createElement("input");
        field.type = "hidden"; field.name = name; field.value = tag.id;
        fields.append(field);
      }
      close();
    };
    const show = (found) => {
      active = found.length ? 0 : -1;
      list.replaceChildren(...found.map((tag) => {
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.setAttribute("role", "option");
        const pic = document.createElement("span");
        pic.className = "mention-pic";
        if (tag.photo) pic.style.backgroundImage = `url("${tag.photo}")`; else pic.textContent = tag.initial;
        const name = document.createElement("strong");
        name.textContent = tag.name;
        button.append(pic, name);
        if (tag.kind === "club") {
          const note = document.createElement("small");
          note.className = "muted";
          note.textContent = "Club";
          button.append(note);
        }
        button.addEventListener("mousedown", (event) => event.preventDefault());  // the text box keeps the cursor
        button.addEventListener("click", () => pick(tag));
        item.append(button);
        return item;
      }));
      mark();
      list.hidden = !found.length;
    };
    const look = () => {
      clearTimeout(timer);
      if (query() === null) { close(); return; }
      timer = setTimeout(async () => {
        const mine = ++asked;
        const typed = query();
        if (typed === null) { close(); return; }
        try {
          const response = await fetch(`${box.dataset.mentionUrl}?q=${encodeURIComponent(typed.trim())}`, { credentials: "same-origin" });
          const found = response.ok ? await response.json() : [];
          if (mine === asked && query() !== null) show(found);
        } catch (error) { close(); }
      }, 150);
    };
    box.addEventListener("input", look);
    box.addEventListener("click", look);
    box.addEventListener("blur", () => setTimeout(close, 200));
    box.addEventListener("keydown", (event) => {
      if (list.hidden) return;
      const buttons = [...list.querySelectorAll("button")];
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        active = (active + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length;
        mark();
      } else if ((event.key === "Enter" || event.key === "Tab") && active >= 0) {
        event.preventDefault();
        buttons[active].click();
      } else if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();  // closes the list, not the post sheet
        close();
      }
    });
  });

  // Poll options, like WhatsApp: typing in the last box adds an empty one under it (up to the limit); emptied boxes
  // at the end go away again, so there's always exactly one "+ Add".
  document.querySelectorAll("[data-poll-options]").forEach((boxes) => {
    const max = parseInt(boxes.closest("[data-poll-fields]").dataset.max, 10) || 12;
    const inputs = () => [...boxes.querySelectorAll("input")];
    const tidy = () => {
      let all = inputs();
      while (all.length > 2 && !all[all.length - 1].value.trim() && !all[all.length - 2].value.trim()
             && document.activeElement !== all[all.length - 2]) {
        all[all.length - 1].remove();
        all = inputs();
      }
      const last = all[all.length - 1];
      if (last.value.trim() && all.length < max) {
        const next = last.cloneNode();
        next.value = "";
        next.setAttribute("aria-label", `Option ${all.length + 1}`);
        last.after(next);
      }
    };
    boxes.addEventListener("input", tidy);
    boxes.addEventListener("keydown", (event) => {  // Enter goes to the next option instead of sending the post
      if (event.key !== "Enter") return;
      event.preventDefault();
      const all = inputs();
      const at = all.indexOf(event.target);
      if (all[at + 1]) all[at + 1].focus();
    });
    boxes.closest("form")?.addEventListener("reset", () => setTimeout(() => inputs().slice(2).forEach((box) => box.remove())));
  });

  // Pull to refresh on the feed (and My clubs): pull down from the very top and let go to load what's new.
  // Phones' own pull-to-refresh is off on these pages (style.css), so there's one, and it works in the
  // home-screen app too. A post you're still typing is never thrown away.
  const pullPage = document.querySelector("[data-pull-refresh]");
  if (pullPage) {
    const NEED = 70;
    const bar = document.createElement("div");
    bar.className = "pull-refresh";
    bar.setAttribute("aria-hidden", "true");
    document.body.appendChild(bar);
    let startY = null;
    let pulled = 0;
    const typing = () => [...document.querySelectorAll("[data-composer] textarea")].some((box) => box.value.trim());
    const reset = () => { bar.style.setProperty("--pull", "0px"); bar.classList.remove("is-on", "is-ready"); };
    window.addEventListener("touchstart", (event) => {
      // (never from a map: dragging a map down is moving the map, not asking for a refresh)
      const onMap = event.target.closest && event.target.closest(".leaflet-container, [data-spot-map], .play-map");
      startY = window.scrollY <= 0 && event.touches.length === 1 && !typing() && !onMap ? event.touches[0].clientY : null;
      pulled = 0;
    }, { passive: true });
    window.addEventListener("touchmove", (event) => {
      if (startY === null) return;
      if (window.scrollY > 0) { startY = null; reset(); return; }
      pulled = Math.max(0, event.touches[0].clientY - startY);
      bar.style.setProperty("--pull", `${Math.min(pulled, 120) * 0.6}px`);
      bar.classList.toggle("is-on", pulled > 8);
      bar.classList.toggle("is-ready", pulled > NEED);
      bar.textContent = pulled > NEED ? "↻ Let go to refresh" : "↓ Pull to refresh";
    }, { passive: true });
    window.addEventListener("touchend", () => {
      if (startY === null) return;
      startY = null;
      if (pulled > NEED) {
        bar.textContent = "Refreshing…";
        bar.classList.add("is-loading");
        window.location.reload();
      } else {
        reset();
      }
    });
  }

  // 🔥, replies, + Follow, I'm in and Delete on feed cards happen in place: the form is sent in the background
  // and only its card (or the replies) is swapped for the fresh one from the page the server answers with, so
  // nothing reloads or jumps. Messages ("Following UW Run Club") show as a toast. Without JavaScript, or if
  // anything goes wrong, the form simply sends the normal way.
  function toast(messages) {
    messages.forEach((flash) => {
      const note = document.createElement("div");
      note.className = `${flash.className} toast`;
      note.setAttribute("role", flash.getAttribute("role") || "status");
      note.textContent = flash.textContent;
      document.body.appendChild(note);
      setTimeout(() => note.classList.add("is-leaving"), 3200);
      setTimeout(() => note.remove(), 3700);
    });
  }
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches || !form.matches("form[data-inplace]")) return;
    // What changes: the form's own card, or (data-swap-target) a list, e.g. the post box refreshes the feed below it
    const box = form.dataset.swapTarget ? document.querySelector(form.dataset.swapTarget) : form.closest("[data-swap][id]");
    if (!box || !box.id || !window.fetch || !window.DOMParser) return;
    event.preventDefault();
    const fallback = () => { delete form.dataset.sending; form.submit(); };
    let response;
    try {
      response = await fetch(form.action, { method: "POST", body: new FormData(form), credentials: "same-origin" });
    } catch (error) { fallback(); return; }
    if (!response.ok || response.redirected && new URL(response.url).pathname === "/login") { fallback(); return; }
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const flashes = [...page.querySelectorAll("main > .flash")];
    toast(flashes);
    const fresh = page.getElementById(box.id);
    if (form.dataset.swapTarget) {  // a post box: it stays, so empty and close it (unless the post was refused)
      delete form.dataset.sending;
      form.querySelectorAll("button").forEach((button) => { button.disabled = false; });
      setTimeout(() => form.querySelectorAll("button").forEach((button) => { button.disabled = false; }));
      if (!flashes.some((flash) => flash.classList.contains("flash-error"))) {
        form.reset();
        if (form.closePostSheet) form.closePostSheet(); else form.classList.remove("is-open");
        form.querySelectorAll("[data-picked]").forEach((line) => { line.hidden = true; line.textContent = ""; });
        form.querySelectorAll("[data-mention-fields]").forEach((fields) => fields.replaceChildren());
        form.querySelectorAll("[data-video-preview]").forEach((box) => {
          const video = box.querySelector("video");
          video.pause();
          if (video.dataset.blob) URL.revokeObjectURL(video.dataset.blob);
          video.removeAttribute("src");
          delete video.dataset.blob;
          box.hidden = true;
          box.querySelector("[data-video-muted]").value = "";
          box.querySelector("[data-video-sound]").textContent = "🔊";
          box.querySelector("[data-video-sound]").setAttribute("aria-pressed", "false");
        });
        form.querySelectorAll("select").forEach((select) => select.dispatchEvent(new Event("change")));
        if (document.activeElement && form.contains(document.activeElement)) document.activeElement.blur();
      }
    }
    if (form.dataset.inplace === "remove") {
      if (/^\/posts\/\d+$/.test(location.pathname)) { location.assign(response.url); return; }  // its own page
      box.classList.add("is-leaving");
      setTimeout(() => box.remove(), 250);
    } else if (fresh) {
      box.replaceWith(fresh);
      // Replies: keep the 💬 number on the card in step ("3 replies")
      const count = fresh.id.startsWith("replies-") && fresh.querySelector(".section-title");
      const button = count && document.querySelector(`[data-replies="${fresh.id}"] span`);
      if (button) button.textContent = parseInt(count.textContent, 10) || "";
    } else if (form.dataset.swapTarget) {
      // (the list isn't on the page it came back with: leave this page as it is)
    } else {
      location.assign(response.url);  // it went somewhere else (e.g. a game's page): follow it
    }
  });

  // <form data-auto-submit>: picking an option shows it right away (the feed's sport picker).
  document.querySelectorAll("form[data-auto-submit] select").forEach((select) => {
    select.addEventListener("change", () => {
      if (select.form.requestSubmit) select.form.requestSubmit(); else select.form.submit();
    });
  });

  // 💬 on a feed card opens the replies right there, under the post (and closes them again), instead of going
  // to the post's own page. Replying in there happens in place too (data-inplace above).
  document.addEventListener("click", async (event) => {
    const link = event.target.closest && event.target.closest("a[data-replies]");
    if (!link || !window.fetch || !window.DOMParser || event.metaKey || event.ctrlKey) return;
    const card = link.closest(".feed-card");
    if (!card) return;
    event.preventDefault();
    const open = card.querySelector(`#${link.dataset.replies}`);
    if (open) {
      open.hidden = !open.hidden;
      link.setAttribute("aria-expanded", open.hidden ? "false" : "true");
      if (!open.hidden) open.querySelector("textarea")?.focus();
      return;
    }
    try {
      const response = await fetch(link.href, { credentials: "same-origin" });
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const section = page.getElementById(link.dataset.replies);
      if (!response.ok || !section) throw new Error("no replies");
      section.classList.add("inline-replies");
      card.appendChild(section);
      link.setAttribute("aria-expanded", "true");
      section.querySelector("textarea")?.focus({ preventScroll: true });
    } catch (error) { window.location.assign(link.href); }
  });

  // Feed photos are small squares: tapping one opens it full screen; swipe, the arrows or ←/→ go through the post's
  // photos; ×, Esc or a tap on the dark part closes it. (Chats have their own viewer in chat.js.)
  if (document.querySelector("[data-photos]")) {
    const viewer = document.createElement("div");
    viewer.className = "lightbox";
    viewer.hidden = true;
    viewer.setAttribute("role", "dialog");
    viewer.setAttribute("aria-modal", "true");
    viewer.setAttribute("aria-label", "Photo");
    const image = document.createElement("img");
    image.alt = "";
    const count = document.createElement("span");
    count.className = "lightbox-count";
    const button = (className, label, text) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = className;
      b.setAttribute("aria-label", label);
      b.textContent = text;
      return b;
    };
    const close = button("lightbox-close", "Close", "×");
    const prev = button("lightbox-prev", "Previous photo", "‹");
    const next = button("lightbox-next", "Next photo", "›");
    viewer.append(image, count, close, prev, next);
    document.body.appendChild(viewer);
    let urls = [];
    let at = 0;
    let from = "";
    let openedFrom = null;
    const show = (i) => {
      at = (i + urls.length) % urls.length;
      image.src = urls[at];
      image.alt = `Photo ${at + 1} of ${urls.length} from ${from}`;
      count.textContent = urls.length > 1 ? `${at + 1} / ${urls.length}` : "";
      prev.hidden = next.hidden = urls.length < 2;
    };
    const shut = () => {
      viewer.hidden = true;
      image.removeAttribute("src");
      if (openedFrom && openedFrom.isConnected) openedFrom.focus({ preventScroll: true });
    };
    document.addEventListener("click", (event) => {
      const thumb = event.target.closest && event.target.closest("[data-photo-index]");
      if (!thumb) return;
      const box = thumb.closest("[data-photos]");
      try { urls = JSON.parse(box.dataset.photos); } catch (error) { return; }
      from = box.dataset.photosFrom || "";
      openedFrom = thumb;
      show(Number(thumb.dataset.photoIndex) || 0);
      viewer.hidden = false;
      close.focus();
    });
    close.addEventListener("click", shut);
    prev.addEventListener("click", () => show(at - 1));
    next.addEventListener("click", () => show(at + 1));
    viewer.addEventListener("click", (event) => { if (event.target === viewer) shut(); });
    document.addEventListener("keydown", (event) => {
      if (viewer.hidden) return;
      if (event.key === "Escape") shut();
      else if (event.key === "ArrowLeft") show(at - 1);
      else if (event.key === "ArrowRight") show(at + 1);
    });
    let startX = null;
    viewer.addEventListener("touchstart", (event) => { startX = event.touches[0].clientX; }, { passive: true });
    viewer.addEventListener("touchend", (event) => {
      if (startX === null) return;
      const moved = event.changedTouches[0].clientX - startX;
      startX = null;
      if (Math.abs(moved) > 50 && urls.length > 1) show(at + (moved < 0 ? 1 : -1));
    });
  }

  // Feed videos play in their small tile with the button at the bottom-left; tapping the video itself opens it
  // full screen (iPhones use their own player for that).
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest && event.target.closest("[data-video-toggle]");
    const video = toggle ? toggle.parentElement.querySelector("video") : event.target.closest && event.target.closest("[data-feed-video]");
    if (!video) return;
    if (toggle) {
      if (video.paused) video.play(); else video.pause();
      return;
    }
    if (video.requestFullscreen) video.requestFullscreen().catch(() => {});
    else if (video.webkitEnterFullscreen) video.webkitEnterFullscreen();
    video.play();
  });
  const syncVideoButton = (event) => {
    const video = event.target;
    if (!video.matches || !video.matches("[data-feed-video]")) return;
    const toggle = video.parentElement.querySelector("[data-video-toggle]");
    toggle.textContent = video.paused ? "▶" : "❚❚";
    toggle.setAttribute("aria-label", video.paused ? "Play the video" : "Pause the video");
  };
  ["play", "pause", "ended"].forEach((type) => document.addEventListener(type, syncVideoButton, true));
  // Feed videos play by themselves, without sound, while they're on screen, and stop when you scroll past (like
  // Instagram). 🔊 at the bottom right turns the sound on.
  const feedVideos = new IntersectionObserver((entries) => entries.forEach((entry) => {
    const video = entry.target;
    if (entry.isIntersecting && entry.intersectionRatio >= 0.6) video.play().catch(() => {});
    else if (!video.paused) video.pause();
  }), { threshold: [0, 0.6] });
  const watchVideos = (root) => root.querySelectorAll && root.querySelectorAll("video[data-feed-video]").forEach((video) => feedVideos.observe(video));
  if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    watchVideos(document);
    new MutationObserver((changes) => changes.forEach((change) => change.addedNodes.forEach(watchVideos)))
      .observe(document.body, { childList: true, subtree: true });  // posts that arrive in place, or "Show older"
  }
  document.addEventListener("click", (event) => {
    const sound = event.target.closest && event.target.closest("[data-feed-sound]");
    if (!sound) return;
    const video = sound.parentElement.querySelector("video");
    video.muted = !video.muted;
    if (!video.muted) video.play().catch(() => {});
    sound.textContent = video.muted ? "🔇" : "🔊";
    sound.setAttribute("aria-pressed", String(!video.muted));
    sound.setAttribute("aria-label", video.muted ? "Turn the sound on" : "Turn the sound off");
  });
  // A video posted without sound (🔇 in the ＋ sheet) stays silent, even if someone turns its sound on.
  document.addEventListener("volumechange", (event) => {
    const video = event.target;
    if (video.matches && video.matches("[data-feed-video][data-muted]") && !video.muted) video.muted = true;
  }, true);

  // <a data-close-details> inside an open <details> (e.g. a club's "Request to join" form): Cancel closes it right
  // there. (Without JavaScript it's a link back to the page, which also closes it.)
  document.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest("[data-close-details]");
    const panel = link && link.closest("details[open]");
    if (!panel) return;
    event.preventDefault();
    panel.open = false;
    panel.querySelector("summary")?.focus();
  });
})();

// Search in long lists: a small box above every long dropdown (sports, places) and above the sports chips,
// so you type "ten" instead of scrolling 40 sports. Options are taken out and put back (phones ignore
// hidden options); the one you picked always stays. Another script rebuilding the list (the places for a sport)
// resets the box.
(function () {
  const fold = (text) => text.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
  const matches = (words, text) => words.every((word) => fold(text).includes(word));
  const LONG = 15;

  function searchBox(label) {
    const input = document.createElement("input");
    input.type = "search";
    input.className = "list-search";
    input.placeholder = `Search ${label}`;
    input.setAttribute("aria-label", `Search ${label}`);
    input.autocomplete = "off";
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") event.preventDefault(); });
    return input;
  }

  document.querySelectorAll("select:not([multiple]):not(.chip)").forEach((select) => {
    if (select.options.length < LONG) return;
    const name = select.name === "sport" ? "sports" : (select.name === "location" ? "places" : "the list");
    const input = searchBox(name);
    const wrap = document.createElement("span");
    wrap.className = "select-search";
    select.before(wrap);
    wrap.append(input, select);
    let snapshot = null;  // every option (and group) before filtering
    const fits = () => { input.hidden = select.options.length < LONG; };  // a short list (3 places) needs no box
    const watch = new MutationObserver(() => { snapshot = null; input.value = ""; fits(); });
    watch.observe(select, { childList: true, subtree: true });
    const autoSubmits = select.matches("[data-autosubmit]") || select.closest("form[data-auto-submit]");
    // Picking from the list writes your pick in the box ("ru" → Running), like an autocomplete.
    // (Also when the list closes: typing "ru" already picked Running, and picking it again changes nothing.)
    const fillIn = () => {
      if (!input.value) return;
      const picked = select.selectedOptions[0];
      input.value = picked && picked.value ? picked.textContent.replace(/^[^A-Za-z0-9]+/, "").trim() : "";
    };
    select.addEventListener("change", (event) => { if (event.isTrusted) fillIn(); });
    select.addEventListener("blur", fillIn);
    input.addEventListener("input", () => {
      if (!snapshot) snapshot = [...select.children].map((node) => [node, node.tagName === "OPTGROUP" ? [...node.children] : null]);
      const words = fold(input.value).split(/\s+/).filter(Boolean);
      const before = select.value;  // clearing the box keeps what's picked now (an option put back can't steal it)
      // Your current pick stays only in filters that apply at once (they'd change without asking otherwise); in a
      // form it goes when it doesn't match, so the box never keeps showing a sport you didn't type (it showed
      // Archery while you searched "ten").
      const keep = (option) => !option.value || (autoSubmits && option.selected) || matches(words, option.textContent);
      const shown = [];
      for (const [node, children] of snapshot) {
        if (!children) { if (keep(node)) shown.push(node); continue; }
        const kept = children.filter(keep);
        node.replaceChildren(...kept);
        if (kept.length) shown.push(node);
      }
      select.replaceChildren(...shown);
      if (!words.length) select.value = before;
      watch.takeRecords();  // our own change: keep the snapshot
      const real = [...select.options].filter((option) => option.value);
      if (words.length && !autoSubmits) {
        // The best match is picked for you, so the box shows it right away: one whose name starts with what you
        // typed ("ten" -> Tennis, not Table Tennis), else the first match; nothing matches -> back to "Choose".
        const start = (option) => fold(option.textContent).replace(/^[^a-z0-9]+/, "").startsWith(words[0]);
        const best = real.find(start) || real[0];
        const value = best ? best.value : "";
        if (select.value !== value) {
          select.value = value;
          select.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
    });
  });

  // The sports chips (sign-up, Your sports): the same box, hiding chips that don't match (ticked ones stay).
  document.querySelectorAll("[data-chip-search]").forEach((grid) => {
    const input = searchBox("sports");
    grid.before(input);
    input.addEventListener("input", () => {
      const words = fold(input.value).split(/\s+/).filter(Boolean);
      grid.querySelectorAll("label").forEach((chip) => {
        chip.hidden = !(chip.querySelector("input").checked || matches(words, chip.textContent));
      });
    });
  });
})();
