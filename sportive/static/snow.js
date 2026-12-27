// A few seconds of light snow when you open Sportive Circle in snow season (December to March), like Netflix's
// winter snow: a little, falling slowly, then gone. Once per visit (a new tab or opening the app again), never on top
// of anything you tap, and skipped for people who turned on "reduce motion" on their device.
(function () {
  if (!document.body.hasAttribute("data-snow")) return;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  try {
    if (sessionStorage.getItem("snow-shown")) return;
    sessionStorage.setItem("snow-shown", "1");
  } catch (e) { /* private mode: just show it */ }

  const canvas = document.createElement("canvas");
  canvas.className = "snowfall";
  canvas.setAttribute("aria-hidden", "true");
  document.body.appendChild(canvas);
  const ctx = canvas.getContext("2d");
  if (!ctx) { canvas.remove(); return; }

  const dark = document.documentElement.dataset.theme === "dark" ||
    (!document.documentElement.dataset.theme && window.matchMedia("(prefers-color-scheme: dark)").matches);
  // White flakes vanish on a white page: in light mode they're a pale ice blue with a soft edge.
  const fill = dark ? "rgba(255,255,255,0.9)" : "rgba(170,190,215,0.85)";

  let width = 0, height = 0, ratio = 1;
  function size() {
    ratio = Math.min(window.devicePixelRatio || 1, 2);
    width = window.innerWidth; height = window.innerHeight;
    canvas.width = width * ratio; canvas.height = height * ratio;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  }
  size();
  window.addEventListener("resize", size);

  const SPAWN_FOR = 3500;   // flakes keep starting for 3.5 s, then the last ones finish falling
  const STOP_AT = 9000;     // and everything is gone by 9 s
  const count = width < 600 ? 28 : 45;   // very little snow; a bit more on a wide screen
  const flakes = [];
  for (let i = 0; i < count; i++) {
    flakes.push({
      x: Math.random() * width,
      y: -10 - Math.random() * 40,
      r: 1.2 + Math.random() * 2.3,
      speed: 35 + Math.random() * 40,          // px per second: slow, like Netflix
      sway: 10 + Math.random() * 18,
      phase: Math.random() * Math.PI * 2,
      start: Math.random() * SPAWN_FOR,
    });
  }

  const began = performance.now();
  let last = began;
  function frame(now) {
    const t = now - began, dt = Math.min((now - last) / 1000, 0.05);
    last = now;
    ctx.clearRect(0, 0, width, height);
    // fade out over the last second
    ctx.globalAlpha = t > STOP_AT - 1000 ? Math.max(0, (STOP_AT - t) / 1000) : 1;
    ctx.fillStyle = fill;
    let falling = 0;
    for (const f of flakes) {
      if (t < f.start || f.y > height + 10) continue;
      falling++;
      f.y += f.speed * dt;
      const x = f.x + Math.sin(f.phase + t / 1000 * 1.3) * f.sway;
      ctx.beginPath();
      ctx.arc(x, f.y, f.r, 0, Math.PI * 2);
      ctx.fill();
    }
    if (t < STOP_AT && (falling || t < SPAWN_FOR)) {
      requestAnimationFrame(frame);
    } else {
      window.removeEventListener("resize", size);
      canvas.remove();
    }
  }
  requestAnimationFrame(frame);
})();
