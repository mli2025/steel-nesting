const defaults = [
  "1,300,2,#5B8FF9",
  "2,280,2,#73D13D",
  "3,360,7,#D980FA"
].join("\n");

const partsInput = document.getElementById("partsInput");
const plateWidthInput = document.getElementById("plateWidth");
const plateHeightInput = document.getElementById("plateHeight");
const gapInput = document.getElementById("gap");
const marginInput = document.getElementById("margin");
const autoNestBtn = document.getElementById("autoNestBtn");
const exportBtn = document.getElementById("exportBtn");
const kpiEl = document.getElementById("kpi");
const canvas = document.getElementById("boardCanvas");
const ctx = canvas.getContext("2d");

partsInput.value = defaults;

let lastResult = null;

function parseParts(text) {
  const rows = text.split("\n").map((s) => s.trim()).filter(Boolean);
  const parts = [];
  rows.forEach((row) => {
    const [partNo, diameter, qty, color] = row.split(",").map((s) => s.trim());
    const d = Number(diameter);
    const q = Number(qty);
    if (!partNo || !Number.isFinite(d) || !Number.isFinite(q) || q <= 0) {
      return;
    }
    for (let i = 0; i < q; i += 1) {
      parts.push({
        partNo,
        diameter: d,
        radius: d / 2,
        color: color || "#91caff"
      });
    }
  });
  return parts.sort((a, b) => b.diameter - a.diameter);
}

function canPlace(candidate, placed, plateW, plateH, margin, gap) {
  const r = candidate.radius;
  if (candidate.x - r < margin) return false;
  if (candidate.y - r < margin) return false;
  if (candidate.x + r > plateW - margin) return false;
  if (candidate.y + r > plateH - margin) return false;

  for (const p of placed) {
    const dx = p.x - candidate.x;
    const dy = p.y - candidate.y;
    const minDist = p.radius + r + gap;
    if (dx * dx + dy * dy < minDist * minDist) return false;
  }
  return true;
}

function nestCircles(parts, plateW, plateH, margin, gap) {
  const placed = [];
  const step = 6;

  for (const part of parts) {
    let found = null;
    for (let y = margin + part.radius; y <= plateH - margin - part.radius; y += step) {
      for (let x = margin + part.radius; x <= plateW - margin - part.radius; x += step) {
        const candidate = { ...part, x, y };
        if (canPlace(candidate, placed, plateW, plateH, margin, gap)) {
          found = candidate;
          break;
        }
      }
      if (found) break;
    }
    if (!found) {
      return { success: false, placed, unplaced: part };
    }
    placed.push(found);
  }

  // Lightweight relaxation, pull each circle down to make result similar to production layout.
  for (let loop = 0; loop < 180; loop += 1) {
    for (let i = 0; i < placed.length; i += 1) {
      const p = placed[i];
      const tryDown = { ...p, y: p.y + 1.8 };
      if (canPlace(tryDown, placed.filter((_, idx) => idx !== i), plateW, plateH, margin, gap)) {
        p.y = tryDown.y;
      }
    }
  }

  return { success: true, placed };
}

function draw(result, plateW, plateH, margin) {
  const pad = 24;
  const sx = (canvas.width - pad * 2) / plateW;
  const sy = (canvas.height - pad * 2) / plateH;
  const scale = Math.min(sx, sy);
  const offsetX = (canvas.width - plateW * scale) / 2;
  const offsetY = (canvas.height - plateH * scale) / 2;

  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = "#f8fafc";
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  ctx.strokeStyle = "#f87171";
  ctx.lineWidth = 2;
  ctx.strokeRect(offsetX, offsetY, plateW * scale, plateH * scale);

  ctx.setLineDash([6, 5]);
  ctx.strokeStyle = "#cbd5e1";
  ctx.strokeRect(
    offsetX + margin * scale,
    offsetY + margin * scale,
    (plateW - margin * 2) * scale,
    (plateH - margin * 2) * scale
  );
  ctx.setLineDash([]);

  result.placed.forEach((p) => {
    ctx.beginPath();
    ctx.fillStyle = p.color;
    ctx.arc(offsetX + p.x * scale, offsetY + p.y * scale, p.radius * scale, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 1;
    ctx.stroke();

    ctx.fillStyle = "#111827";
    ctx.font = `${Math.max(12, 16 * scale)}px "Segoe UI"`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(p.partNo, offsetX + p.x * scale, offsetY + p.y * scale);
  });
}

function calcAndRender() {
  const plateW = Number(plateWidthInput.value);
  const plateH = Number(plateHeightInput.value);
  const gap = Number(gapInput.value);
  const margin = Number(marginInput.value);
  const parts = parseParts(partsInput.value);
  if (!parts.length) {
    kpiEl.textContent = "没有可用零件数据。";
    return;
  }

  const result = nestCircles(parts, plateW, plateH, margin, gap);
  if (!result.success) {
    kpiEl.textContent = `排版失败：零件 ${result.unplaced.partNo} (D${result.unplaced.diameter}) 无法放入钢板。`;
    return;
  }

  const totalArea = parts.reduce((sum, p) => sum + Math.PI * p.radius * p.radius, 0);
  const plateArea = plateW * plateH;
  const utilization = (totalArea / plateArea) * 100;
  lastResult = {
    plate: { width: plateW, height: plateH, gap, margin },
    placed: result.placed.map((p) => ({
      part_no: p.partNo,
      diameter: p.diameter,
      x: Number(p.x.toFixed(2)),
      y: Number(p.y.toFixed(2)),
      color: p.color
    })),
    utilization: Number(utilization.toFixed(2))
  };

  draw(result, plateW, plateH, margin);
  kpiEl.innerHTML = [
    `排版状态：<b>成功</b>`,
    `零件数量：<b>${parts.length}</b>`,
    `钢板尺寸：<b>${plateW} x ${plateH} mm</b>`,
    `利用率：<b>${utilization.toFixed(2)}%</b>`
  ].join("<br>");
}

autoNestBtn.addEventListener("click", calcAndRender);
exportBtn.addEventListener("click", () => {
  if (!lastResult) {
    kpiEl.textContent = "请先点击自动排版。";
    return;
  }
  const blob = new Blob([JSON.stringify(lastResult, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "nest-result.json";
  a.click();
  URL.revokeObjectURL(a.href);
});

calcAndRender();
