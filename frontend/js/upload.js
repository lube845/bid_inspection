/* 上传相关的纯配置与校验逻辑：限额读取、扩展名校验、自动拆批、413 二分重试。
   界面与请求发送仍由 app.js 负责，这里只提供可注入请求实现的独立能力。 */
(function () {
  "use strict";

  const { num } = window.BidUI;

  /* 只列出**真正能解析**的格式：DOC 与旧版二进制 WPS 解析必失败，
     不再接受上传，否则用户要经历「上传成功 → 解析失败」才知道不支持。
     压缩包由服务端安全展开成独立文档。 */
  const UPLOAD_EXTENSIONS = [".pdf", ".docx", ".xlsx", ".txt", ".md", ".wps"];
  const UPLOAD_ARCHIVE_EXTENSIONS = [".zip", ".7z"];
  const UPLOAD_ACCEPT = [...UPLOAD_EXTENSIONS, ...UPLOAD_ARCHIVE_EXTENSIONS].join(",");
  const UPLOAD_UNSUPPORTED_HINT = "不支持旧版 DOC 文件，请先在 Word / WPS 中另存为 DOCX 或 PDF 后上传";
  const MB = 1024 * 1024;

  /* 上限从 /upload-config 读取；加载失败时退回服务端部署默认值 */
  let uploadConfig = {
    max_file_mb: 500,
    max_archive_mb: 500,
    max_batch_mb: 500,
    max_archive_entries: 500,
    max_documents_per_target: 30,
    allowed_extensions: ["pdf", "docx", "xlsx", "txt", "md", "wps"],
    archive_extensions: ["zip", "7z"],
  };
  let uploadConfigPromise = null;

  function getUploadConfig() {
    return uploadConfig;
  }

  function loadUploadConfig(apiFn) {
    if (!uploadConfigPromise) {
      const request = typeof apiFn === "function"
        ? apiFn
        : (typeof window.api === "function" ? window.api : null);
      if (!request) return Promise.resolve(uploadConfig);
      uploadConfigPromise = request("/upload-config")
        .then((config) => {
          if (config) uploadConfig = { ...uploadConfig, ...config };
          return uploadConfig;
        })
        .catch(() => uploadConfig);
    }
    return uploadConfigPromise;
  }

  /* 单个文件的前置校验：返回 issue 代码供界面分类提示，null 表示可上传。 */
  function uploadFileIssue(file, config = uploadConfig) {
    const ext = `.${file.name.split(".").pop() || ""}`.toLowerCase();
    if (ext === ".doc") return "legacy_doc";
    const isArchive = UPLOAD_ARCHIVE_EXTENSIONS.includes(ext);
    if (!isArchive && !UPLOAD_EXTENSIONS.includes(ext)) return "unsupported";
    const limitMb = isArchive ? num(config.max_archive_mb, 500) : num(config.max_file_mb, 500);
    if (file.size > limitMb * MB) return "oversized";
    return null;
  }

  /* 按批次上限拆包：单个大压缩包允许独占一批，保证它总能传上去。 */
  function buildUploadBatches(files, maxBatchBytes) {
    const batches = [];
    let current = [];
    let currentBytes = 0;
    files.forEach((file) => {
      if (current.length && currentBytes + file.size > maxBatchBytes) {
        batches.push(current);
        current = [];
        currentBytes = 0;
      }
      current.push(file);
      currentBytes += file.size;
    });
    if (current.length) batches.push(current);
    return batches;
  }

  function isPayloadTooLarge(error) {
    return error.status === 413 || /超过|过大|too large|request entity/i.test(error.message || "");
  }

  /* 请求体超限（413 / nginx 拒绝）时二分重试，避免整批文件一起失败。 */
  async function sendUploadBatchWithSplit(files, send) {
    try {
      return await send(files);
    } catch (error) {
      if (isPayloadTooLarge(error) && files.length > 1) {
        const middle = Math.ceil(files.length / 2);
        const left = await sendUploadBatchWithSplit(files.slice(0, middle), send);
        const right = await sendUploadBatchWithSplit(files.slice(middle), send);
        return {
          items: [...(left.items || []), ...(right.items || [])],
          rejected: [...(left.rejected || []), ...(right.rejected || [])],
          archives: [...(left.archives || []), ...(right.archives || [])],
        };
      }
      throw error;
    }
  }

  window.BidUI = Object.assign(window.BidUI || {}, {
    UPLOAD_EXTENSIONS, UPLOAD_ARCHIVE_EXTENSIONS, UPLOAD_ACCEPT,
    UPLOAD_UNSUPPORTED_HINT, MB,
    getUploadConfig, loadUploadConfig, uploadFileIssue,
    buildUploadBatches, isPayloadTooLarge, sendUploadBatchWithSplit,
  });
})();
