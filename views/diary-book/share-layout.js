/* A5 page layout, local preview and PDF. All coordinates below are PDF points.
 * Only the finished page's drawing commands feed the PDF (including text selection). */
window.DiaryShareLayout = (() => {
  "use strict";

  const W = 148 * 72 / 25.4, H = 210 * 72 / 25.4;
  const M = 34, INNER = W - 2 * M, BOTTOM = H - 52;
  const PAPER = "#faf6ed", INK = "#332c27", RUST = "#a4523c", MUTED = "#726556", RULE = "#d7cbbb";
  const SERIF = 'Georgia, "Noto Serif CJK SC", "Source Han Serif SC", "Songti SC", SimSun, serif';
  const SANS = 'Arial, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif';
  const style = (size, family, color, weight = 400) => ({ size, font: weight + " " + size + "px " + family, color });
  const BODY = style(11.4, SERIF, INK), MARK = style(7.8, SANS, RUST, 600);
  const NOTE = style(10, SERIF, INK), NUMBER = style(9, SANS, RUST, 600);
  const LABEL = style(9, SANS, MUTED), MONTH = style(11, SANS, INK, 600);
  const BIG_DAY = style(47, SERIF, RUST), BRAND = style(9.5, SERIF, INK, 600);
  const metrics = document.createElement("canvas").getContext("2d");
  const graphemes = typeof Intl.Segmenter === "function" ? new Intl.Segmenter("zh", { granularity: "grapheme" }) : null;

  function width(text, face) {
    metrics.font = face.font;
    metrics.fontKerning = "none";
    return metrics.measureText(text).width;
  }

  // Keep a closing punctuation mark or superscript with the preceding character,
  // and prefer breaks between words. Unbroken long URLs/words may wrap mid-word.
  function canBreak(left, right) {
    if (right.marker || /[（《〈「『【“‘([{]$/u.test(left.text)) return false;
    if (/^[，。、；：？！）》〉」』】”’.,!?:;)\]}]/u.test(right.text)) return false;
    return !(/[a-zA-Z0-9_]$/u.test(left.text) && /^[a-zA-Z0-9_]/u.test(right.text));
  }

  function wrap(tokens, limit, firstIndent = 0) {
    const lines = [];
    let start = 0;
    while (start < tokens.length) {
      let end = start, lastBreak = start, used = start === 0 ? firstIndent : 0;
      while (end < tokens.length) {
        if (end > start && canBreak(tokens[end - 1], tokens[end])) lastBreak = end;
        const next = used + tokens[end].width;
        if (end > start && next > limit) break;
        used = next;
        end++;
      }
      if (end < tokens.length && lastBreak > start) end = lastBreak;
      lines.push(tokens.slice(start, end));
      start = end;
    }
    return lines;
  }

  // Diaries store plain text. Full entries commonly use 【标题】; the excerpt
  // reader also recognizes bracketed and Markdown headings. An unmarked short
  // line opening a block can be a section name when followed by prose.
  function firstLineIndent(text, paragraphs, index) {
    const heading = /^(?:【[^】]+】|\[[^\]]+\]|\*\*.+\*\*|——.+——)[：:]?$/u.test(text.trimEnd())
      || /^#{1,6}\s+\S/u.test(text);
    const listOrQuote = /^(?:[-*+•]\s+|\d+[.)]\s+|(?:\d+|[一二三四五六七八九十]+)、|>)/u.test(text);
    if (heading || listOrQuote) return 0;
    const startsBlock = index === 0 || !paragraphs[index - 1].trim();
    if (startsBlock && /^[\p{L}\p{N} ·]{1,20}[：:]?$/u.test(text.trimEnd())) {
      const next = paragraphs[index + 1]?.trim() || "";
      const proseFollows = next ? next.length > text.length :
        (paragraphs[index + 2]?.trim().length || 0) >= Math.max(16, text.length * 2);
      if (proseFollows) return 0;
    }
    return BODY.size * 2;
  }

  function create({ date, weekday, body, notes = [], signature = "", edited = false, image = null }) {
    const pages = [];
    const measures = new Map();
    function token(text, face, underline = false, marker = false) {
      let cache = measures.get(face);
      if (!cache) { cache = new Map(); measures.set(face, cache); }
      if (!cache.has(text)) cache.set(text, width(text, face));
      return { text, face, width: cache.get(text), underline, marker };
    }
    function eachGrapheme(text, visit) {
      if (graphemes) {
        for (const { segment, index } of graphemes.segment(text)) visit(segment, index);
      } else {
        let index = 0;
        for (const char of text) { visit(char, index); index += char.length; }
      }
    }
    function plainLines(text, face, limit) {
      const lines = [];
      for (const part of text.split(/\r\n?|\n/)) {
        const tokens = [];
        eachGrapheme(part, char => tokens.push(token(char, face)));
        lines.push(...(tokens.length ? wrap(tokens, limit) : [[]]));
      }
      return lines;
    }
    let page, y;
    function textRun(text, x, baseline, face) {
      const w = width(text, face);
      page.push({ kind: "text", text, x, y: baseline, face, w });
      return w;
    }
    function rect(x, top, w, h, color) { page.push({ kind: "rect", x, y: top, w, h, color }); }
    function line(x, top, length, thickness = 0.6, color = RULE) { rect(x, top, length, thickness, color); }
    function drawLine(tokens, x, baseline) {
      for (let i = 0; i < tokens.length;) {
        const first = tokens[i++];
        let text = first.text;
        while (i < tokens.length && tokens[i].face === first.face && tokens[i].underline === first.underline) {
          text += tokens[i++].text;
        }
        const w = textRun(text, x, baseline - (first.marker ? 4.4 : 0), first.face);
        if (first.underline) line(x, baseline + 2.7, w, 0.7, "#b87960");
        x += w;
      }
    }
    const [year, month, day] = date.split("-");
    function newPage() {
      page = [];
      pages.push(page);
      if (pages.length === 1) {
        const dayWidth = textRun(day, M - 1, 68, BIG_DAY);
        const stampX = M + dayWidth + 12;
        textRun(year + " 年 " + Number(month) + " 月", stampX, 49, MONTH);
        textRun(weekday, stampX, 66, LABEL);
        line(M, 83, INNER);
        y = 99;
      } else {
        textRun(date + "   " + weekday, M, 36, LABEL);
        line(M, 45, INNER);
        y = 57;
      }
    }
    newPage();
    if (image && image.naturalWidth && image.naturalHeight) {
      const scale = Math.min(INNER / image.naturalWidth, 143 / image.naturalHeight);
      const w = image.naturalWidth * scale, h = image.naturalHeight * scale;
      page.push({ kind: "image", image, x: (W - w) / 2, y, w, h });
      y += h + 13;
    }

    const noteRows = [];
    notes.forEach((note, index) => {
      plainLines(note.note, NOTE, INNER - 43).forEach((row, i) => {
        noteRows.push({ row, number: i === 0 ? String(index + 1) : "", gap: i === 0 && index > 0 ? 5 : 0 });
      });
    });
    const signatureRows = signature ? plainLines(signature, LABEL, INNER - 13) : [];
    const signSpace = signatureRows.length ? signatureRows.length * 13 + 10 : 0;
    const cardSpace = noteRows.length ? 37 + noteRows.reduce((sum, row) => sum + 14.3 + row.gap, 0) : 0;
    // Move the final couple of lines with a short notes panel or signature, so a
    // closing page never consists solely of a name or a single short footnote.
    const tailSpace = cardSpace < 165 ? cardSpace + signSpace : 0;
    const ordered = notes.map((note, index) => ({ ...note, number: index + 1 })).sort((a, b) => a.start - b.start);
    let offset = 0, noteIndex = 0, pendingGap = 0;
    const paragraphs = body.replace(/\n+$/, "").split("\n");
    for (let part = 0; part < paragraphs.length; part++) {
      const paragraph = paragraphs[part];
      // Treat existing leading spaces as layout so an already-indented diary
      // still starts at two em. Annotation offsets remain in the original text.
      const text = paragraph.trimStart();
      const textStart = offset + paragraph.length - text.length;
      const tokens = [];
      eachGrapheme(text, (char, index) => {
        const pos = textStart + index;
        while (noteIndex < ordered.length && ordered[noteIndex].end <= pos) noteIndex++;
        const n = ordered[noteIndex];
        const marked = n && pos >= n.start && pos < n.end;
        tokens.push(token(char, BODY, !!marked));
        if (marked && n.end <= pos + char.length) tokens.push(token(String(n.number), MARK, false, true));
      });
      offset += paragraph.length + 1;
      if (!tokens.length) { pendingGap = 8; continue; }
      y += pendingGap;
      const indent = firstLineIndent(text, paragraphs, part);
      const rows = wrap(tokens, INNER, indent);
      for (let i = 0; i < rows.length; i++) {
        const remaining = rows.length - i;
        const ending = part === paragraphs.length - 1 && remaining <= 2;
        const space = ending ? 18.4 * remaining + tailSpace : 18.4;
        if (y + space > BOTTOM) newPage();
        drawLine(rows[i], M + (i === 0 ? indent : 0), y + 12);
        y += 18.4;
      }
      pendingGap = 3;
    }

    // Place notes towards the foot of the last sheet. Long notes flow across as
    // many pages as needed; the shaded panel and heading are redrawn on each.
    let rowIndex = 0;
    while (rowIndex < noteRows.length) {
      y += 8;
      const top = y, start = rowIndex;
      let height = 29;
      while (rowIndex < noteRows.length) {
        const item = noteRows[rowIndex];
        const needed = 14.3 + (rowIndex === start ? 0 : item.gap);
        if (top + height + needed > BOTTOM) break;
        height += needed;
        rowIndex++;
      }
      if (rowIndex === noteRows.length && top + height + signSpace > BOTTOM) {
        // Put the end of a long note and its signature together.
        const last = noteRows[--rowIndex];
        height -= 14.3 + (rowIndex === start ? 0 : last.gap);
      }
      if (rowIndex === start) { newPage(); continue; }
      // Avoid leaving the first line of a new multiline note alone at the bottom.
      if (rowIndex - start > 1 && noteRows[rowIndex - 1].number && noteRows[rowIndex] && !noteRows[rowIndex].number) {
        height -= 14.3 + noteRows[--rowIndex].gap;
      }
      const final = rowIndex === noteRows.length;
      const cardY = final && start === 0 ? Math.max(top, BOTTOM - height - signSpace) : top;
      rect(M, cardY, INNER, height, "#f0e9dc");
      rect(M, cardY, 1.8, height, "#b58366");
      textRun(start ? "页末批注（续）" : "页末批注", M + 12, cardY + 14, NUMBER);
      let baseline = cardY + 29;
      for (let i = start; i < rowIndex; i++) {
        const item = noteRows[i];
        if (i !== start) baseline += item.gap;
        if (item.number) textRun(item.number, M + 12, baseline, NUMBER);
        drawLine(item.row, M + 31, baseline);
        baseline += 14.3;
      }
      y = cardY + height;
      if (!final) newPage();
    }
    if (signatureRows.length) {
      y += 10;
      y = Math.max(y, BOTTOM - signatureRows.length * 13);
      for (const row of signatureRows) {
        if (y + 13 > BOTTOM + 0.01) newPage();
        const text = row.map(item => item.text).join("");
        textRun(text, W - M - width(text, LABEL), y + 9, LABEL);
        y += 13;
      }
    }

    pages.forEach((commands, i) => {
      page = commands;
      line(M, H - 40, INNER);
      textRun("Memory Diary · 记忆日记", M, H - 24, BRAND);
      const folio = (edited ? "经编辑   ·   " : "") + (i + 1) + " / " + pages.length;
      textRun(folio, W - M - width(folio, LABEL), H - 24, LABEL);
    });
    function drawPage(canvas, index, pixelWidth = 840) {
      canvas.width = Math.max(1, Math.round(pixelWidth));
      canvas.height = Math.round(canvas.width * H / W);
      const ctx = canvas.getContext("2d", { alpha: false });
      ctx.setTransform(canvas.width / W, 0, 0, canvas.height / H, 0, 0);
      ctx.fillStyle = PAPER;
      ctx.fillRect(0, 0, W, H);
      ctx.fontKerning = "none";
      for (const item of pages[index]) {
        if (item.kind === "text") {
          ctx.font = item.face.font;
          ctx.fillStyle = item.face.color;
          ctx.fillText(item.text, item.x, item.y);
        } else if (item.kind === "rect") {
          ctx.fillStyle = item.color;
          ctx.fillRect(item.x, item.y, item.w, item.h);
        } else {
          ctx.drawImage(item.image, item.x, item.y, item.w, item.h);
        }
      }
    }
    return {
      pageCount: pages.length,
      drawPage,
      pdfBlob: (isCurrent = () => true) => encodePDF(pages, drawPage, isCurrent),
    };
  }

  // PDF 1.4, one JPEG per sheet. Embedded empty Type 3 glyphs with ToUnicode
  // provide a selectable text layer, including characters outside the BMP.
  // Each glyph is mapped from text actually painted by drawPage, never from
  // the source entry or response. No font files or original image metadata.
  const fixed = n => Number(n.toFixed(3)).toString();
  const hex = n => n.toString(16).padStart(2, "0");
  function unicodeHex(char) {
    let result = "";
    for (let i = 0; i < char.length; i++) result += char.charCodeAt(i).toString(16).padStart(4, "0");
    return result;
  }
  function pdfWriter() {
    const objects = [];
    function add(parts) { objects.push(parts); return objects.length; }
    function stream(data, dictionary = "") {
      return add(["<< /Length " + (typeof data === "string" ? data.length : data.size) + " " + dictionary + " >>\nstream\n", data, "\nendstream"]);
    }
    function finish(root) {
      const chunks = ["%PDF-1.4\n"], offsets = ["0000000000 65535 f \n"];
      let position = chunks[0].length;
      objects.forEach((parts, i) => {
        offsets.push(String(position).padStart(10, "0") + " 00000 n \n");
        for (const part of [String(i + 1) + " 0 obj\n", ...parts, "\nendobj\n"]) {
          chunks.push(part);
          position += typeof part === "string" ? part.length : part.size;  // PDF syntax is ASCII
        }
      });
      chunks.push("xref\n0 " + offsets.length + "\n", ...offsets, "trailer\n<< /Size " + offsets.length + " /Root " + root + " 0 R >>\nstartxref\n" + position + "\n%%EOF\n");
      return new Blob(chunks, { type: "application/pdf" });
    }
    return { add, stream, finish };
  }
  function selectionFonts(pdf, pages) {
    const alphabet = new Map();
    for (const page of pages) for (const item of page) {
      if (item.kind === "text") for (const char of item.text) {
        if (!alphabet.has(char)) alphabet.set(char, alphabet.size);
      }
    }
    const chars = Array.from(alphabet.keys());
    const glyph = pdf.stream("1000 0 0 -220 1000 800 d1\n");
    const fonts = [];
    for (let start = 0; start < chars.length; start += 255) {
      const subset = chars.slice(start, start + 255);
      const mappings = subset.map((c, i) => "<" + hex(i + 1) + "> <" + unicodeHex(c) + ">");
      const groups = [];
      for (let i = 0; i < mappings.length; i += 100) {
        const group = mappings.slice(i, i + 100);
        groups.push(group.length + " beginbfchar\n" + group.join("\n") + "\nendbfchar");
      }
      const cmap = pdf.stream("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n/CMapName /DiaryUnicode def\n/CMapType 2 def\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n" + groups.join("\n") + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n");
      const names = subset.map((_, i) => "/g" + (i + 1));
      const font = pdf.add(["<< /Type /Font /Subtype /Type3 /FontBBox [0 -220 1000 800] /FontMatrix [0.001 0 0 0.001 0 0] /Resources << >> /CharProcs << " +
        names.map(n => n + " " + glyph + " 0 R").join(" ") + " >> /FirstChar 1 /LastChar " + names.length +
        " /Encoding << /Type /Encoding /Differences [1 " + names.join(" ") + "] >> /Widths [" + names.map(() => "1000").join(" ") +
        "] /ToUnicode " + cmap + " 0 R >>"]);
      fonts.push("/F" + fonts.length + " " + font + " 0 R");
    }
    return { alphabet, resources: fonts.join(" ") };
  }
  function selectionText(item, alphabet) {
    if (!item.text || !item.w) return "";
    const parts = ["BT 3 Tr 1 0 0 1 " + fixed(item.x) + " " + fixed(H - item.y) + " Tm"];
    const chars = Array.from(item.text);
    const advances = chars.map(c => width(c, item.face));
    const total = advances.reduce((a, b) => a + b, 0);
    if (!total) return "";
    // Match each character's measured advance. TJ offsets are in thousandths
    // of an em; the line's overall advance matches the shaped canvas run.
    let bank = -1;
    chars.forEach((c, i) => {
      const index = alphabet.get(c), nextBank = Math.floor(index / 255);
      if (nextBank !== bank) {
        if (bank !== -1) parts.push("] TJ");
        parts.push("/F" + nextBank + " " + fixed(item.face.size) + " Tf [");
        bank = nextBank;
      }
      const encoded = "<" + hex(index % 255 + 1) + ">";
      const adjustment = Math.round(1000 * (1 - advances[i] * item.w / total / item.face.size));
      parts.push(adjustment ? encoded + " " + adjustment : encoded);
    });
    parts.push("] TJ ET\n");
    return parts.join(" ");
  }
  async function encodePDF(pages, drawPage, isCurrent) {
    const check = () => { if (!isCurrent()) throw new DOMException("分享预览已变更", "AbortError"); };
    check();
    const pdf = pdfWriter(), children = [], pageIds = [];
    const tree = pdf.add(children);
    const root = pdf.add(["<< /Type /Catalog /Pages " + tree + " 0 R >>"]);
    const { alphabet, resources } = selectionFonts(pdf, pages);
    const canvas = document.createElement("canvas");
    try {
      for (let i = 0; i < pages.length; i++) {
        check();
        drawPage(canvas, i, 1320);
        const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.94));
        check();
        if (!jpeg || jpeg.type !== "image/jpeg") throw new Error("浏览器未能生成 PDF 页图，请重试。");
        const img = pdf.stream(jpeg, "/Type /XObject /Subtype /Image /Width " + canvas.width + " /Height " + canvas.height + " /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode");
        const ink = pages[i].filter(item => item.kind === "text").map(item => selectionText(item, alphabet)).join("");
        const contents = pdf.stream("q " + fixed(W) + " 0 0 " + fixed(H) + " 0 0 cm /PageImage Do Q\n" + ink);
        pageIds.push(pdf.add(["<< /Type /Page /Parent " + tree + " 0 R /MediaBox [0 0 " + fixed(W) + " " + fixed(H) +
          "] /Resources << /XObject << /PageImage " + img + " 0 R >> /Font << " + resources + " >> >> /Contents " + contents + " 0 R >>"]));
      }
      children.push("<< /Type /Pages /Count " + pages.length + " /Kids [" + pageIds.map(id => id + " 0 R").join(" ") + "] >>");
      return pdf.finish(root);
    } finally {
      canvas.width = canvas.height = 1;
    }
  }
  return { create };
})();
