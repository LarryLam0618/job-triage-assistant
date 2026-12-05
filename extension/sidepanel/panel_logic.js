// Pure helpers for the application side panel (no chrome.* or DOM access, so they are testable).

export const DEFAULT_SETTINGS = { apiBaseUrl: "http://127.0.0.1:8000", apiKey: "" };

export function panelUrl(apiBaseUrl, { url, jobId } = {}) {
  const base = `${apiBaseUrl.replace(/\/+$/, "")}/api/panel`;
  const params = new URLSearchParams();
  if (jobId != null) params.set("job_id", String(jobId));
  else if (url && /^https?:\/\//.test(url)) params.set("url", url);
  const query = params.toString();
  return query ? `${base}?${query}` : base;
}

// Turn the /api/panel response into copyable sections, most useful first.
export function buildSections(data) {
  const sections = [];
  const pack = data?.job?.pack;
  if (pack) {
    const letter = (pack.cover_letter_final || "").trim();
    if (letter) {
      sections.push({ heading: "Cover letter", items: [{ label: "Cover letter", text: letter }] });
    }
    const bullets = (pack.cv_suggestions || [])
      .map((s, i) => ({
        label: `For: ${s.jd_requirement}`,
        text: (s.rewritten_bullet || "").trim(),
        key: `bullet-${i}`,
      }))
      .filter((item) => item.text);
    if (bullets.length) sections.push({ heading: "CV bullets", items: bullets });
  }
  const answers = (data?.answers || [])
    .filter((a) => (a.answer || "").trim())
    .map((a) => ({ label: a.label, text: a.answer.trim(), key: `answer-${a.key}` }));
  if (answers.length) sections.push({ heading: "Saved answers", items: answers });
  return sections;
}

export function statusLine(data) {
  const job = data?.job;
  if (!job) return "No captured job matches this page. Pick a job below.";
  if (job.triage_status === "APPLIED") return "Already marked as applied.";
  if (!job.pack) return "No application pack yet: open the job in the app and press Prepare application.";
  if ((job.pack.warnings || []).length) return `${job.pack.warnings.length} warning(s): check the pack page before sending.`;
  return "Copy each item, paste it into the form, then review before you submit.";
}
