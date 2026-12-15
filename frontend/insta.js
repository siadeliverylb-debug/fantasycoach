// Draws SIA's captain picks / differentials as Instagram-ready PNGs, in the
// browser (no image library on the server). Data comes from the same public
// JSON the /captain-picks and /differentials pages use.

const gateEl = document.getElementById("insta-gate-message");
const contentEl = document.getElementById("insta-content");
const statusEl = document.getElementById("insta-load-status");

const C = {
  bgTop: "#0d0b2e",
  bgBottom: "#1c1450",
  green: "#00ff87",
  white: "#ffffff",
  muted: "#a9a6d4",
  card: "rgba(255,255,255,0.06)",
  cardBorder: "rgba(255,255,255,0.10)",
};
const FONT = "'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif";

function font(weight, size) {
  return `${weight} ${size}px ${FONT}`;
}

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

// Shrinks the font until `text` fits in maxWidth (names like "Calvert-Lewin").
function fitText(ctx, text, weight, size, maxWidth, minSize = 28) {
  let s = size;
  ctx.font = font(weight, s);
  while (s > minSize && ctx.measureText(text).width > maxWidth) {
    s -= 2;
    ctx.font = font(weight, s);
  }
  return s;
}

// Word-wraps into at most maxLines lines, ending with "…" if cut short.
function wrapLines(ctx, text, maxWidth, maxLines) {
  const words = (text || "").split(/\s+/).filter(Boolean);
  const lines = [];
  let line = "";
  for (let i = 0; i < words.length; i++) {
    const test = line ? `${line} ${words[i]}` : words[i];
    if (ctx.measureText(test).width <= maxWidth) {
      line = test;
      continue;
    }
    if (line) lines.push(line);
    line = words[i];
    if (lines.length === maxLines) {
      line = "";
      break;
    }
  }
  if (line && lines.length < maxLines) lines.push(line);
  const usedWords = lines.join(" ").split(/\s+/).filter(Boolean).length;
  if (usedWords < words.length && lines.length) {
    let last = lines[lines.length - 1];
    while (last && ctx.measureText(`${last}…`).width > maxWidth) last = last.replace(/\s*\S+$/, "");
    lines[lines.length - 1] = `${last}…`;
  }
  return lines;
}

function loadImage(src) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => resolve(null); // a missing logo shouldn't block the post
    img.src = src;
  });
}

function drawBackground(ctx, w, h) {
  const g = ctx.createLinearGradient(0, 0, 0, h);
  g.addColorStop(0, C.bgTop);
  g.addColorStop(1, C.bgBottom);
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, w, h);
  // Soft green glow behind the title, echoing the logo.
  const glow = ctx.createRadialGradient(w * 0.85, h * 0.08, 0, w * 0.85, h * 0.08, w * 0.7);
  glow.addColorStop(0, "rgba(0,255,135,0.16)");
  glow.addColorStop(1, "rgba(0,255,135,0)");
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, w, h);
}

// kind: "captains" | "differentials"; format: "post" | "story"
function drawPicks(canvas, data, kind, format, logo) {
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;
  const isStory = format === "story";
  const pad = 70;
  drawBackground(ctx, W, H);

  // Header: logo + brand + gameweek badge.
  let y = isStory ? 120 : 70;
  const logoSize = 110;
  if (logo) {
    ctx.save();
    roundRect(ctx, pad, y, logoSize, logoSize, 22);
    ctx.clip();
    ctx.drawImage(logo, pad, y, logoSize, logoSize);
    ctx.restore();
  }
  ctx.textBaseline = "middle";
  ctx.fillStyle = C.white;
  ctx.font = font(800, 40);
  ctx.fillText("FANTASY COACH", pad + logoSize + 26, y + 38);
  ctx.fillStyle = C.green;
  ctx.font = font(700, 30);
  ctx.fillText("AI coach SIA", pad + logoSize + 26, y + 82);

  const badge = `GW${data.gameweek}`;
  ctx.font = font(800, 40);
  const bw = ctx.measureText(badge).width + 48;
  roundRect(ctx, W - pad - bw, y + 25, bw, 62, 31);
  ctx.fillStyle = C.green;
  ctx.fill();
  ctx.fillStyle = C.bgTop;
  ctx.fillText(badge, W - pad - bw + 24, y + 57);

  // Title.
  y += logoSize + (isStory ? 110 : 100);
  ctx.textBaseline = "alphabetic";
  ctx.fillStyle = C.white;
  ctx.font = font(900, isStory ? 104 : 92);
  ctx.fillText(kind === "captains" ? "CAPTAIN PICKS" : "DIFFERENTIALS", pad, y);
  y += isStory ? 64 : 56;
  ctx.fillStyle = C.muted;
  ctx.font = font(600, 36);
  ctx.fillText(
    kind === "captains" ? `SIA's top 5 armband options for Gameweek ${data.gameweek}` : `Under 10% owned, strong numbers - Gameweek ${data.gameweek}`,
    pad,
    y
  );

  // Pick rows.
  const picks = (data.picks || []).slice(0, 5);
  y += isStory ? 50 : 44;
  // Stories: keep the footer clear of Instagram's reply bar at the bottom.
  const footerH = isStory ? 330 : 150;
  const gap = isStory ? 22 : 18;
  const rowH = Math.min(isStory ? 230 : 172, (H - y - footerH - gap * (picks.length - 1)) / Math.max(picks.length, 1));
  const rowW = W - pad * 2;

  picks.forEach((p, i) => {
    const top = y + i * (rowH + gap);
    const highlight = kind === "captains" && i === 0;
    roundRect(ctx, pad, top, rowW, rowH, 24);
    ctx.fillStyle = highlight ? "rgba(0,255,135,0.12)" : C.card;
    ctx.fill();
    ctx.lineWidth = highlight ? 4 : 2;
    ctx.strokeStyle = highlight ? C.green : C.cardBorder;
    ctx.stroke();

    // Rank circle.
    const cx = pad + 70;
    const cy = top + (isStory ? 72 : rowH / 2);
    ctx.beginPath();
    ctx.arc(cx, cy, 40, 0, Math.PI * 2);
    ctx.fillStyle = highlight ? C.green : "rgba(255,255,255,0.12)";
    ctx.fill();
    ctx.fillStyle = highlight ? C.bgTop : C.white;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = font(900, 40);
    ctx.fillText(highlight ? "C" : String(i + 1), cx, cy + 2);
    ctx.textAlign = "left";

    // Name (+ ownership pill for differentials).
    const textX = pad + 140;
    let pillW = 0;
    const pill = kind === "differentials" ? `${p.ownership_percent}% owned` : "";
    if (pill) {
      ctx.font = font(800, 28);
      pillW = ctx.measureText(pill).width + 36;
    }
    const nameMax = rowW - 140 - 30 - (pillW ? pillW + 20 : 0);
    const nameY = isStory ? top + 56 : top + rowH / 2 - 22;
    ctx.textBaseline = "middle";
    ctx.fillStyle = C.white;
    fitText(ctx, p.web_name || "", 800, 54, nameMax);
    ctx.fillText(p.web_name || "", textX, nameY);
    if (pill) {
      const px = pad + rowW - 30 - pillW;
      roundRect(ctx, px, nameY - 24, pillW, 48, 24);
      ctx.fillStyle = C.green;
      ctx.fill();
      ctx.fillStyle = C.bgTop;
      ctx.font = font(800, 28);
      ctx.fillText(pill, px + 18, nameY + 1);
    }

    // Meta line.
    ctx.fillStyle = C.muted;
    const meta = `${p.position} · ${p.team_short} · £${Number(p.price_m).toFixed(1)}m · ${p.opponent}`;
    fitText(ctx, meta, 600, 32, rowW - 170, 22);
    ctx.fillText(meta, textX, nameY + 52);

    // Stories have room for SIA's one-line reasoning.
    if (isStory) {
      ctx.fillStyle = "rgba(255,255,255,0.82)";
      ctx.font = font(500, 27);
      const lines = wrapLines(ctx, p.reason, rowW - 170, 2);
      lines.forEach((ln, li) => ctx.fillText(ln, textX, nameY + 98 + li * 35));
    }
  });

  // Footer call to action.
  ctx.textBaseline = "alphabetic";
  const fy = H - (isStory ? 190 : 70);
  ctx.fillStyle = C.green;
  ctx.font = font(800, isStory ? 46 : 38);
  ctx.fillText(isStory ? "Full reasons + rate your team free" : "Full reasons + free team rating", pad, fy - (isStory ? 60 : 50));
  ctx.fillStyle = C.white;
  ctx.font = font(800, isStory ? 52 : 42);
  ctx.fillText(isStory ? "fantasycoach.org  ·  link in bio" : "fantasycoach.org  ·  link in bio", pad, fy);
}

function caption(data, kind) {
  const picks = (data.picks || []).slice(0, 5);
  const lines = picks.map((p, i) => {
    const mark = kind === "captains" && i === 0 ? "👑" : `${i + 1}.`;
    const own = kind === "differentials" ? `, ${p.ownership_percent}% owned` : "";
    return `${mark} ${p.web_name} (${p.team_short}, £${Number(p.price_m).toFixed(1)}m${own}) ${p.opponent}`;
  });
  const head =
    kind === "captains"
      ? `🎯 GW${data.gameweek} CAPTAIN PICKS by SIA, our AI coach`
      : `💎 GW${data.gameweek} DIFFERENTIALS - under 10% owned, picked by SIA`;
  const ask =
    kind === "captains"
      ? "Who's getting your armband this week? 👇\nمين رح تحط كابتن هالأسبوع؟ 👇"
      : "Brave enough to bring one in? 👇\nمين الـ differential تبعك هالأسبوع؟ 👇";
  return [
    head,
    "",
    ...lines,
    "",
    ask,
    "",
    "Full reasoning + rate your own team free 👉 link in bio (fantasycoach.org)",
    "",
    "#FPL #FPLLebanon #FantasyPremierLeague #FPLCommunity #FPLFamily #فانتازي",
  ].join("\n");
}

function addActions(canvasId, filename) {
  const canvas = document.getElementById(canvasId);
  const box = document.querySelector(`.insta-actions[data-canvas="${canvasId}"]`);
  box.innerHTML = "";

  const dl = document.createElement("button");
  dl.type = "button";
  dl.className = "insta-btn";
  dl.textContent = "Download PNG";
  dl.addEventListener("click", () => {
    canvas.toBlob((blob) => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    }, "image/png");
  });
  box.appendChild(dl);

  // Phones: share straight into the Instagram app.
  if (navigator.canShare) {
    const share = document.createElement("button");
    share.type = "button";
    share.className = "insta-btn secondary";
    share.textContent = "Share…";
    share.addEventListener("click", () => {
      canvas.toBlob(async (blob) => {
        const file = new File([blob], filename, { type: "image/png" });
        if (!navigator.canShare({ files: [file] })) return;
        try {
          await navigator.share({ files: [file] });
        } catch {
          /* user closed the share sheet */
        }
      }, "image/png");
    });
    box.appendChild(share);
  }
}

document.querySelectorAll("[data-copy]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const ta = document.getElementById(btn.dataset.copy);
    try {
      await navigator.clipboard.writeText(ta.value);
    } catch {
      ta.select();
      document.execCommand("copy");
    }
    const old = btn.textContent;
    btn.textContent = "Copied ✓";
    setTimeout(() => (btn.textContent = old), 1500);
  });
});

async function fetchPicks(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url} → HTTP ${res.status}`);
  return res.json();
}

async function init() {
  try {
    const me = await fetch("/api/me");
    if (me.status === 401) {
      gateEl.innerHTML = 'Not logged in. <a href="/">Go to the app</a> and log in first.';
      gateEl.hidden = false;
      return;
    }
    const user = await me.json();
    if (!user.is_admin) {
      gateEl.textContent = "Admin access required. This account isn't an admin.";
      gateEl.hidden = false;
      return;
    }
  } catch (err) {
    gateEl.textContent = `Error: ${err.message}`;
    gateEl.hidden = false;
    return;
  }
  contentEl.hidden = false;

  const [logo, caps, diffs] = await Promise.all([
    loadImage("/static/logo.jpg"),
    fetchPicks("/api/public/captain-picks").catch((e) => ({ error: e.message })),
    fetchPicks("/api/public/differentials").catch((e) => ({ error: e.message })),
  ]);

  const problems = [];
  for (const [data, kind, prefix, cap] of [
    [caps, "captains", "cap", "cap-caption"],
    [diffs, "differentials", "diff", "diff-caption"],
  ]) {
    if (data.error || !(data.picks || []).length) {
      problems.push(`${kind}: ${data.error || "no picks yet"}`);
      continue;
    }
    drawPicks(document.getElementById(`${prefix}-post`), data, kind, "post", logo);
    drawPicks(document.getElementById(`${prefix}-story`), data, kind, "story", logo);
    addActions(`${prefix}-post`, `fantasycoach-gw${data.gameweek}-${kind}-post.png`);
    addActions(`${prefix}-story`, `fantasycoach-gw${data.gameweek}-${kind}-story.png`);
    document.getElementById(cap).value = caption(data, kind);
  }
  statusEl.textContent = problems.length
    ? `Couldn't load: ${problems.join("; ")}. SIA may be down (check Anthropic credits) - try again shortly.`
    : `Gameweek ${caps.gameweek} - ready to post.`;
}

init();
