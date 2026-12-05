import { describe, expect, it } from "vitest";
import { buildSections, panelUrl, statusLine } from "../sidepanel/panel_logic.js";

const pack = {
  cover_letter_final: "Dear Hiring Manager,\n...\n[Your Name]",
  warnings: [],
  cv_suggestions: [
    { jd_requirement: "REST APIs", rewritten_bullet: "Built async REST endpoints in FastAPI." },
    { jd_requirement: "empty", rewritten_bullet: "   " },
  ],
};

describe("application side panel logic", () => {
  it("builds the panel URL from a page URL or a job id", () => {
    expect(panelUrl("http://127.0.0.1:8000/", { url: "https://hk.jobsdb.com/job/1?x=1" })).toBe(
      "http://127.0.0.1:8000/api/panel?url=https%3A%2F%2Fhk.jobsdb.com%2Fjob%2F1%3Fx%3D1"
    );
    expect(panelUrl("http://127.0.0.1:8000", { jobId: 7 })).toBe(
      "http://127.0.0.1:8000/api/panel?job_id=7"
    );
    expect(panelUrl("http://127.0.0.1:8000", { url: "chrome://newtab" })).toBe(
      "http://127.0.0.1:8000/api/panel"
    );
  });

  it("orders cover letter, CV bullets, then non-empty answers", () => {
    const sections = buildSections({
      job: { job_id: 1, pack },
      answers: [
        { key: "notice_period", label: "Notice period", answer: "1 month" },
        { key: "blank", label: "Blank", answer: "  " },
      ],
    });
    expect(sections.map((s) => s.heading)).toEqual(["Cover letter", "CV bullets", "Saved answers"]);
    expect(sections[1].items).toHaveLength(1);
    expect(sections[2].items).toEqual([
      { label: "Notice period", text: "1 month", key: "answer-notice_period" },
    ]);
  });

  it("still offers answers when no job matches the page", () => {
    const data = { job: null, answers: [{ key: "a", label: "A", answer: "x" }], recent: [] };
    expect(buildSections(data).map((s) => s.heading)).toEqual(["Saved answers"]);
    expect(statusLine(data)).toMatch(/No captured job/);
  });

  it("explains each job state", () => {
    expect(statusLine({ job: { triage_status: "APPLIED", pack } })).toMatch(/Already/);
    expect(statusLine({ job: { triage_status: "NEW", pack: null } })).toMatch(/Prepare application/);
    expect(
      statusLine({ job: { triage_status: "NEW", pack: { ...pack, warnings: ["x"] } } })
    ).toMatch(/1 warning/);
  });
});
