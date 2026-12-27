// Snow season (December to March): when you open Sportive Circle, a real snowfall for a few seconds. Three layers
// of flakes (far ones small and slow, close ones big, soft and faster), some of them six-pointed crystals that spin,
// a gust of wind that comes and goes, and a little snow settling along the bottom of the screen before it all melts
// away. It snows for 10 seconds even if you open other pages meanwhile, then fades. Once per visit (a new tab or
// opening the app again). Never in the way of a tap, and skipped for people who
// turned on "reduce motion" on their device.
(function () {
  if (!document.body.hasAttribute("data-snow")) return;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  // The snowfall keeps going while you tap around: each page picks it up where the last one left off, until it has
  // snowed for 10 seconds and faded out. After that, nothing until your next visit (a new tab, or reopening the app).
  const DURATION = 12000;             // 10 s of snow, then a 2 s fade
  const FADE = 2000;
  let already = 0;
  try {
    const started = Number(sessionStorage.getItem("snow-started"));
    if (sessionStorage.getItem("snow-shown") && !started) return;   // (shown before this change, in this visit)
    if (started) {
      already = Date.now() - started;
      if (already < 0 || already >= DURATION) return;
    } else {
      sessionStorage.setItem("snow-started", String(Date.now()));
      sessionStorage.setItem("snow-shown", "1");
    }
  } catch (e) { /* private mode: just show it */ }

  const canvas = document.createElement("canvas");
  canvas.className = "snowfall";
  canvas.setAttribute("aria-hidden", "true");
  document.body.appendChild(canvas);
  const ctx = canvas.getContext("2d");
  if (!ctx) { canvas.remove(); return; }

  const root = document.documentElement;
  const dark = root.dataset.theme === "dark" ||
    (!root.dataset.theme && window.matchMedia("(prefers-color-scheme: dark)").matches);
  // White snow disappears on a white page, so while it snows the page dims under a cool, wintry sky (darker at the
  // top, clear at the bottom) and the flakes are bright white with an icy blue rim. The sky lifts as the snow ends.
  const core = dark ? "255,255,255" : "255,255,255";
  const edge = dark ? "220,232,255" : "150,178,215";

  let width = 0, height = 0, ratio = 1;
  function size() {
    ratio = Math.min(window.devicePixelRatio || 1, 2);
    width = window.innerWidth; height = window.innerHeight;
    canvas.width = Math.round(width * ratio); canvas.height = Math.round(height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  }
  size();
  window.addEventListener("resize", size);

  // Each flake look is drawn once into a small picture and reused: smooth even with a hundred flakes on a phone.
  function sprite(px, draw) {
    const c = document.createElement("canvas");
    c.width = c.height = Math.ceil(px * ratio);
    const g = c.getContext("2d");
    g.scale(ratio, ratio);
    draw(g, px / 2);
    return c;
  }
  function dot(blur) {
    return sprite(32, (g, m) => {
      const r = m - 1;
      const grad = g.createRadialGradient(m, m, 0, m, m, r);
      grad.addColorStop(0, `rgba(${core},1)`);
      grad.addColorStop(blur ? 0.25 : 0.45, `rgba(${core},0.95)`);
      grad.addColorStop(blur ? 0.6 : 0.75, `rgba(${edge},0.75)`);
      grad.addColorStop(1, `rgba(${edge},0)`);
      g.fillStyle = grad;
      g.beginPath(); g.arc(m, m, r, 0, Math.PI * 2); g.fill();
    });
  }
  function crystal() {
    return sprite(48, (g, m) => {
      g.strokeStyle = "rgba(255,255,255,0.95)";
      g.lineCap = "round";
      g.lineWidth = 2.2;
      g.shadowColor = "rgba(90,120,170,0.55)"; g.shadowBlur = 2;
      const arm = m - 4;
      for (let i = 0; i < 6; i++) {
        const a = (Math.PI / 3) * i;
        g.beginPath(); g.moveTo(m, m); g.lineTo(m + Math.cos(a) * arm, m + Math.sin(a) * arm); g.stroke();
        for (const at of [0.45, 0.72]) {        // the little branches on each arm
          const bx = m + Math.cos(a) * arm * at, by = m + Math.sin(a) * arm * at, len = arm * 0.28;
          for (const side of [-1, 1]) {
            const b = a + side * Math.PI / 4;
            g.beginPath(); g.moveTo(bx, by); g.lineTo(bx + Math.cos(b) * len, by + Math.sin(b) * len); g.stroke();
          }
        }
      }
    });
  }
  const looks = { sharp: dot(false), soft: dot(true), crystal: crystal() };

  const phone = width < 600;
  const count = phone ? 90 : 160;
  // far: small and slow; mid; near: big, soft, quick. Some crystals in the middle and near layers.
  const layers = [
    { share: 0.45, size: [2.5, 4.5], speed: [35, 55], alpha: 0.55, look: "sharp", crystals: 0 },
    { share: 0.38, size: [4.5, 8], speed: [55, 90], alpha: 0.85, look: "sharp", crystals: 0.1 },
    { share: 0.17, size: [10, 16], speed: [95, 140], alpha: 0.9, look: "soft", crystals: 0.3 },
  ];
  const rand = (lo, hi) => lo + Math.random() * (hi - lo);
  const flakes = [];
  for (const layer of layers) {
    const n = Math.round(count * layer.share);
    for (let i = 0; i < n; i++) {
      const isCrystal = Math.random() < layer.crystals;
      flakes.push({
        x: Math.random() * (width + 80) - 40,
        // half already on screen, so it's snowing from the first frame; the rest come in from above
        y: Math.random() < 0.5 ? Math.random() * height * 0.8 : -rand(10, height * 0.5),
        size: isCrystal ? rand(16, phone ? 24 : 30) : rand(...layer.size),
        speed: rand(...layer.speed) * (isCrystal ? 0.7 : 1),
        sway: rand(8, 26),
        swaySpeed: rand(0.6, 1.6),
        phase: Math.random() * Math.PI * 2,
        spin: isCrystal ? rand(-1.2, 1.2) : 0,
        angle: Math.random() * Math.PI,
        alpha: layer.alpha * rand(0.8, 1),
        depth: layer.speed[0] / 130,           // how much the wind pushes it
        look: isCrystal ? "crystal" : layer.look,
        landed: false,
      });
    }
  }

  // Snow settling along the bottom: small soft mounds where flakes land, gone when the snow melts.
  const STEP = 6;
  const COLS = Math.ceil(width / STEP) + 1;
  const drift = new Float32Array(COLS);
  const MAX_DRIFT = phone ? 10 : 14;
  const col = (x) => Math.max(0, Math.min(COLS - 1, Math.floor(x / STEP)));

  let sky;
  function paintSky() {
    sky = ctx.createLinearGradient(0, 0, 0, height);
    sky.addColorStop(0, dark ? "rgba(10,14,30,0.35)" : "rgba(28,36,72,0.36)");
    sky.addColorStop(0.55, dark ? "rgba(10,14,30,0.15)" : "rgba(28,36,72,0.18)");
    sky.addColorStop(1, "rgba(28,36,72,0)");
  }
  paintSky();
  window.addEventListener("resize", paintSky);

  const began = performance.now() - already;   // a page opened mid-snowfall carries on from the same moment
  let last = began;
  function frame(now) {
    const t = now - began;
    const dt = Math.min((now - last) / 1000, 0.05);
    last = now;
    const fade = t > DURATION - FADE ? Math.max(0, (DURATION - t) / FADE) : Math.min(1, t / 400);  // in at the start
    // a gust of wind from the left that builds and settles, on top of a gentle steady breeze
    const wind = 18 + Math.sin(t / 1400) * 30 + Math.max(0, Math.sin(t / 2600 - 0.8)) * 45;

    ctx.clearRect(0, 0, width, height);
    ctx.globalAlpha = fade;
    ctx.fillStyle = sky;
    ctx.fillRect(0, 0, width, height);
    for (const f of flakes) {
      if (f.landed) continue;
      f.y += f.speed * dt;
      f.x += wind * f.depth * dt;
      f.angle += f.spin * dt;
      if (f.y > height - drift[col(f.x)] - f.size * 0.3) {
        if (f.look !== "crystal" && f.x > 0 && f.x < width) {     // it lands and adds to the snow on the ground
          const c = col(f.x);
          for (let k = -2; k <= 2; k++) {
            const j = c + k;
            if (j >= 0 && j < COLS) drift[j] = Math.min(MAX_DRIFT, drift[j] + f.size * 0.22 * (1 - Math.abs(k) / 3));
          }
        }
        if (t < DURATION - FADE - 1500) {   // flakes start again at the top until the snow eases off
          f.y = -rand(10, 60); f.x = Math.random() * (width + 80) - 40;
        } else {
          f.landed = true;
          continue;
        }
      }
      if (f.x > width + 40) f.x -= width + 80;
      const x = f.x + Math.sin(f.phase + (t / 1000) * f.swaySpeed) * f.sway;
      const img = looks[f.look];
      ctx.globalAlpha = f.alpha * fade;
      if (f.spin) {
        ctx.save();
        ctx.translate(x, f.y); ctx.rotate(f.angle);
        ctx.drawImage(img, -f.size / 2, -f.size / 2, f.size, f.size);
        ctx.restore();
      } else {
        ctx.drawImage(img, x - f.size / 2, f.y - f.size / 2, f.size, f.size);
      }
    }

    // the snow on the ground: a soft bank along the bottom, smoothed so it looks like drifts, not bars
    ctx.globalAlpha = 0.95 * fade;
    ctx.beginPath();
    ctx.moveTo(0, height);
    for (let j = 0; j < COLS; j++) {
      const h = (drift[Math.max(0, j - 1)] + drift[j] * 2 + drift[Math.min(COLS - 1, j + 1)]) / 4;
      ctx.lineTo(j * STEP, height - h);
    }
    ctx.lineTo(width, height);
    ctx.closePath();
    const bank = ctx.createLinearGradient(0, height - MAX_DRIFT, 0, height);
    bank.addColorStop(0, `rgba(${core},1)`);
    bank.addColorStop(1, "rgba(222,234,248,1)");
    ctx.fillStyle = bank;
    if (!dark) { ctx.shadowColor = "rgba(90,120,160,0.35)"; ctx.shadowBlur = 4; ctx.shadowOffsetY = -1; }
    ctx.fill();
    ctx.shadowColor = "transparent"; ctx.shadowBlur = 0; ctx.shadowOffsetY = 0;

    if (t < DURATION) {
      requestAnimationFrame(frame);
    } else {
      window.removeEventListener("resize", size);
      window.removeEventListener("resize", paintSky);
      canvas.remove();
    }
  }
  requestAnimationFrame(frame);
})();
