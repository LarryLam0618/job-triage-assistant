import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { JSDOM } from "jsdom";
import { describe, expect, it } from "vitest";
import { extractJobFromDocument } from "../content/extractor.js";

function loadFixture(name, url) {
  const html = readFileSync(resolve(import.meta.dirname, "fixtures", name), "utf-8");
  const dom = new JSDOM(html, { url });
  return { doc: dom.window.document, win: dom.window };
}

describe("Chrome Extension DOM Extractor", () => {
  it("extracts @graph JobPosting JSON-LD cleanly without nav noise", () => {
    const { doc, win } = loadFixture(
      "linkedin_jsonld.html",
      "https://www.linkedin.com/jobs/search/?currentJobId=987654321"
    );
    const result = extractJobFromDocument(doc, win);
    expect(result.source).toBe("linkedin");
    expect(result.extraction_method).toBe("json_ld");
    expect(result.raw_url).toBe("https://www.linkedin.com/jobs/view/987654321");
    expect(result.company).toBe("Harbour AI Limited");
    expect(result.title).toBe("Junior Backend Software Engineer");
    expect(result.cleaned_text).toContain("FastAPI and PostgreSQL");
    expect(result.cleaned_text).not.toContain("unrelated recommended jobs");
  });

  it("extracts JobsDB job detail pane via domain selectors", () => {
    const { doc, win } = loadFixture(
      "jobsdb_selector.html",
      "https://hk.jobsdb.com/job/7654321"
    );
    const result = extractJobFromDocument(doc, win);
    expect(result.source).toBe("jobsdb");
    expect(result.extraction_method).toBe("selector");
    expect(result.company).toBe("Victoria FinTech Ltd");
    expect(result.title).toBe("Backend Developer (Python)");
    expect(result.cleaned_text).toContain("Fluent Cantonese required");
    expect(result.cleaned_text).not.toContain("JobsDB Navigation Bar");
  });

  it("prefers manual user text selection when >= 50 characters", () => {
    const { doc, win } = loadFixture(
      "indeed_selector.html",
      "https://hk.indeed.com/viewjob?jk=abcd1234"
    );
    win.getSelection = () => ({
      toString: () =>
        "Manual selection: Build Python FastAPI microservices and SQLite pipelines in HK.",
    });
    const result = extractJobFromDocument(doc, win);
    expect(result.source).toBe("indeed");
    expect(result.extraction_method).toBe("selection");
    expect(result.company).toBe("Kowloon Cloud");
    expect(result.cleaned_text).toContain("Manual selection: Build Python FastAPI");
  });
});
