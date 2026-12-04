/* A draft lives only while the dialog is open. The reader supplies the
 * authenticated save action for the page that opened this dialog. */
window.DiaryShareEditor = (() => {
  const byId = (id) => document.getElementById(id);
  const dialog = byId("shareDialog");
  const body = byId("shareBody");
  const signature = byId("shareSignature");
  const annotationSwitch = byId("shareNotes");
  const imageSelect = byId("shareImage");
  const canvas = byId("sharePreview");
  const download = byId("shareDownload");
  const saveLocal = byId("shareSaveLocal");
  const status = byId("shareStatus");
  let draft = null;
  let pictures = [];
  let layout = null;
  let page = 0;
  let revision = 0;
  let fileUrl = "";
  let fileBlob = null;
  let savingRevision = -1;
  let savedRevision = -1;
  let timer = null;

  // Match the first free occurrence, in the same order as the reader.
  // An edit can remove a quote or put it inside an earlier annotation.
  function locateNotes(text, annotations) {
    const notes = [];
    const occupied = Array.from(text.matchAll(/^[^\S\n]*——.+——[^\S\n]*$/gm),
      (match) => ({ start: match.index, end: match.index + match[0].length }));
    for (const { anchor, note } of annotations) {
      let start = text.indexOf(anchor);
      while (start !== -1) {
        const end = start + anchor.length;
        const overlap = occupied.find((item) => start < item.end && end > item.start);
        if (!overlap) {
          notes.push({ start, end, note });
          occupied.push({ start, end });
          break;
        }
        start = text.indexOf(anchor, overlap.end);
      }
    }
    return notes;
  }

  function showResult(message = "", path = "") {
    byId("shareResultMessage").textContent = message;
    byId("shareSavedPath").textContent = path;
    byId("shareSavedPath").hidden = !path;
    byId("shareResult").hidden = !message;
  }

  function updateSaveButtons() {
    const local = Boolean(draft?.localLimit);
    const tooLarge = local && fileBlob && fileBlob.size > draft.localLimit;
    saveLocal.hidden = !local;
    saveLocal.disabled = !fileBlob || !local || tooLarge || savingRevision === revision || savedRevision === revision;
    saveLocal.classList.toggle("share-primary", local && !tooLarge);
    download.classList.toggle("share-primary", !local || Boolean(tooLarge));
    download.disabled = !fileBlob;
    if (tooLarge) status.textContent = "此 PDF 超过本机保存上限，可使用浏览器下载。";
  }

  function invalidateFile() {
    revision += 1;
    clearTimeout(timer);
    fileBlob = null;
    showResult();
    updateSaveButtons();
    if (fileUrl) URL.revokeObjectURL(fileUrl);
    fileUrl = "";
  }

  function close() {
    draft = null;
    invalidateFile();
    if (dialog.open) dialog.close();
    layout = null;
    pictures = [];
    body.value = "";
    signature.value = "";
    annotationSwitch.checked = false;
    imageSelect.replaceChildren();
    status.textContent = "";
    byId("shareDate").textContent = "";
    byId("shareNoteCount").textContent = "";
    byId("sharePageInfo").textContent = "";
    canvas.width = canvas.height = 1;
  }

  function draw() {
    canvas.hidden = !layout;
    byId("sharePrev").disabled = !layout || page === 0;
    byId("shareNext").disabled = !layout || page + 1 === layout.pageCount;
    byId("sharePageInfo").textContent = layout ? `${page + 1} / ${layout.pageCount}` : "—";
    if (layout) layout.drawPage(canvas, page);
  }

  function refresh() {
    if (!draft) return;
    invalidateFile();
    const current = revision;
    const isCurrent = () => revision === current && draft && draft.isCurrent();
    const text = body.value;
    const notes = locateNotes(text, draft.annotations);
    byId("shareNoteCount").textContent = notes.length
      ? `正文中可定位 ${notes.length} 条` : "当前正文中没有可定位的批注";
    layout = null;
    if (!text.trim()) {
      draw();
      status.textContent = "请保留至少一段正文。";
      return;
    }
    try {
      layout = window.DiaryShareLayout.create({
        date: draft.date, weekday: draft.weekday, body: text,
        notes: annotationSwitch.checked ? notes : [],
        image: imageSelect.value === "" ? null : pictures[Number(imageSelect.value)],
        signature: signature.value.trim(), edited: text !== draft.body,
      });
      page = Math.min(page, layout.pageCount - 1);
      draw();
    } catch {
      layout = null;
      draw();
      status.textContent = "预览生成失败，请重新打开这一页再试。";
      return;
    }
    status.textContent = "正在准备 PDF…";
    // Prepare the exact visible revision before enabling Download. A tap on a
    // phone can then save it within the original browser user gesture.
    const proof = layout;
    timer = setTimeout(async () => {
      try {
        const blob = await proof.pdfBlob(isCurrent);
        if (!isCurrent()) return;
        fileUrl = URL.createObjectURL(blob);
        fileBlob = blob;
        status.textContent = `共 ${proof.pageCount} 页`;
        updateSaveButtons();
      } catch {
        if (isCurrent()) status.textContent = "文件生成失败，请缩短正文或移除配图后重试。";
      }
    }, 220);
  }

  // The reader decodes images sequentially. Keep an already-selected image
  // when another illustration arrives while the user is editing.
  function updateImages(images) {
    if (!draft) return;
    const previous = imageSelect.value === "" ? null : pictures[Number(imageSelect.value)];
    pictures = images;
    imageSelect.replaceChildren(new Option("不带配图", ""));
    images.forEach((_, i) => imageSelect.add(new Option(`第 ${i + 1} 幅插图`, String(i))));
    const selected = previous ? images.indexOf(previous) : -1;
    imageSelect.value = selected < 0 ? "" : String(selected);
    byId("shareImageRow").hidden = !images.length;
    if (previous && selected < 0) refresh();
  }

  function open(source, images, isCurrent, { capabilities, save }) {
    close();
    draft = { ...source, isCurrent, save, localLimit: 0 };
    const opened = draft;
    // Browsers can download even if the host lacks the local-save API.
    capabilities().then((info) => {
      if (opened !== draft || !isCurrent()) return;
      if (info?.local_save === true && Number.isSafeInteger(info.max_pdf_bytes) && info.max_pdf_bytes > 0) {
        draft.localLimit = info.max_pdf_bytes;
        updateSaveButtons();
      }
    }).catch(() => {});
    page = 0;
    body.value = source.body;
    byId("shareDate").textContent = `${source.date} · ${source.weekday}`;
    byId("shareNotesRow").hidden = !source.annotations.length;
    updateImages(images);
    dialog.showModal();
    dialog.querySelector(".share-workspace").scrollTop = 0;
    dialog.querySelector(".share-proof").scrollTop = 0;
    dialog.querySelector(".share-controls").scrollTop = 0;
    refresh();
  }

  body.addEventListener("input", refresh);
  signature.addEventListener("input", refresh);
  imageSelect.addEventListener("change", refresh);
  annotationSwitch.addEventListener("change", refresh);
  byId("sharePrev").addEventListener("click", () => { page -= 1; draw(); });
  byId("shareNext").addEventListener("click", () => { page += 1; draw(); });
  byId("shareJump").addEventListener("click", () => {
    const preview = dialog.querySelector(".share-proof");
    preview.focus({ preventScroll: true });
    preview.scrollIntoView({ block: "start" });
  });
  byId("shareCancel").addEventListener("click", close);
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
  saveLocal.addEventListener("click", async () => {
    if (saveLocal.disabled || !draft?.isCurrent()) return;
    const current = revision;
    const isCurrent = () => current === revision && draft && draft.isCurrent();
    savingRevision = current;
    updateSaveButtons();
    showResult("正在保存到本机下载文件夹…");
    try {
      const result = await draft.save(fileBlob, isCurrent);
      if (!isCurrent()) return;
      if (!result || typeof result.saved_to !== "string" || !result.saved_to) {
        throw new Error("没有收到保存路径，请检查本机下载文件夹。");
      }
      savedRevision = current;
      showResult(result.revealed ? "已保存，已请求文件管理器打开保存位置。" : "已保存，但未能打开文件位置。请按下方路径找到文件。", result.saved_to);
    } catch (error) {
      if (isCurrent()) showResult(error.message || "未收到本机保存结果，请检查下载文件夹或使用浏览器下载。");
    } finally {
      if (savingRevision === current) {
        savingRevision = -1;
        updateSaveButtons();
      }
    }
  });

  download.addEventListener("click", () => {
    if (!draft || !draft.isCurrent() || !fileUrl) return;
    const link = document.createElement("a");
    link.href = fileUrl;
    link.download = `记忆日记-${draft.date}.pdf`;
    dialog.append(link);
    link.click();
    link.remove();
    const message = `已请求下载「${link.download}」，可在浏览器的下载记录中查看。`;
    if (savedRevision === revision) status.textContent = message;
    else showResult(message);
  });
  window.addEventListener("pagehide", close);
  return { open, close, updateImages };
})();
