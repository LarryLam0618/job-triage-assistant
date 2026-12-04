/**
 * Ordered DOM extractor for job postings:
 * 1) JSON-LD (@type: JobPosting, including @graph arrays)
 * 2) User text selection override (window.getSelection >= 50 chars)
 * 3) Domain-specific JD container selectors (LinkedIn, JobsDB, Indeed)
 */

const DOMAIN_SELECTORS = {
  linkedin: {
    jd: [
      ".jobs-description__content",
      ".jobs-box__html-content",
      ".show-more-less-html__markup",
      "[data-job-id] .jobs-description",
    ],
    title: [
      ".job-details-jobs-unified-top-card__job-title",
      ".top-card-layout__title",
      "h1",
    ],
    company: [
      ".job-details-jobs-unified-top-card__company-name",
      ".topcard__org-name-link",
    ],
  },
  jobsdb: {
    jd: [
      "[data-automation='jobAdDetails']",
      "[data-automation='jobDescription']",
      "main article",
    ],
    title: ["[data-automation='job-detail-title']", "h1"],
    company: ["[data-automation='advertiser-name']"],
  },
  indeed: {
    jd: ["#jobDescriptionText", ".jobsearch-JobComponent-description"],
    title: [".jobsearch-JobInfoHeader-title", "h1"],
    company: ["[data-testid='inlineHeader-companyName']", "[data-company-name]"],
  },
};

export function detectSource(hostname) {
  const host = (hostname || "").toLowerCase();
  if (host.endsWith("linkedin.com")) return "linkedin";
  if (host.endsWith("jobsdb.com")) return "jobsdb";
  if (host.includes("indeed.")) return "indeed";
  return "other";
}

export function stripHtml(htmlOrText) {
  if (!htmlOrText) return "";
  const withBreaks = String(htmlOrText)
    .replace(/<\/(p|div|li|br|h[1-6]|tr)>/gi, "\n")
    .replace(/<br\s*\/?>/gi, "\n");
  const stripped = withBreaks.replace(/<[^>]+>/g, " ");
  return stripped
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/[ \t]+/g, " ")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function isJobPostingType(typeVal) {
  if (Array.isArray(typeVal)) {
    return typeVal.some((t) => String(t).toLowerCase() === "jobposting");
  }
  return String(typeVal || "").toLowerCase() === "jobposting";
}

function findJobPostingInJsonLd(node) {
  if (!node || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const item of node) {
      const found = findJobPostingInJsonLd(item);
      if (found) return found;
    }
    return null;
  }
  if (isJobPostingType(node["@type"])) {
    return node;
  }
  if (Array.isArray(node["@graph"])) {
    return findJobPostingInJsonLd(node["@graph"]);
  }
  return null;
}

function firstText(doc, selectors) {
  for (const sel of selectors) {
    const el = doc.querySelector(sel);
    if (el && el.textContent && el.textContent.trim()) {
      return el.textContent.trim();
    }
  }
  return null;
}

export function extractJobFromDocument(doc, win) {
  const href = win?.location?.href || "";
  const hostname = win?.location?.hostname || "";
  const source = detectSource(hostname);
  const config = DOMAIN_SELECTORS[source] || { jd: ["main", "article"], title: ["h1"], company: [] };

  // 1. JSON-LD JobPosting
  const ldScripts = doc.querySelectorAll('script[type="application/ld+json"]');
  for (const script of ldScripts) {
    try {
      const parsed = JSON.parse(script.textContent || "");
      const posting = findJobPostingInJsonLd(parsed);
      if (posting && posting.description) {
        const cleaned = stripHtml(posting.description);
        if (cleaned.length >= 20) {
          return {
            source,
            raw_url: posting.url || href,
            company: posting.hiringOrganization?.name?.trim() || firstText(doc, config.company),
            title: posting.title?.trim() || firstText(doc, config.title),
            cleaned_text: cleaned,
            extraction_method: "json_ld",
          };
        }
      }
    } catch {
      // Ignore malformed JSON-LD script tags and continue hierarchy.
    }
  }

  // 2. Manual user selection override
  const selectedText = win?.getSelection ? String(win.getSelection().toString() || "").trim() : "";
  if (selectedText.length >= 50) {
    return {
      source,
      raw_url: href,
      company: firstText(doc, config.company),
      title: firstText(doc, config.title) || doc.title || null,
      cleaned_text: stripHtml(selectedText),
      extraction_method: "selection",
    };
  }

  // 3. Domain container selector
  for (const sel of config.jd) {
    const container = doc.querySelector(sel);
    if (container) {
      const cleaned = stripHtml(container.innerHTML || container.textContent || "");
      if (cleaned.length >= 20) {
        return {
          source,
          raw_url: href,
          company: firstText(doc, config.company),
          title: firstText(doc, config.title) || doc.title || null,
          cleaned_text: cleaned,
          extraction_method: "selector",
        };
      }
    }
  }

  throw new Error("Could not locate JobPosting JSON-LD, selection, or domain JD container.");
}

if (typeof window !== "undefined") {
  window.__jobTriageExtract = () => extractJobFromDocument(document, window);
}
