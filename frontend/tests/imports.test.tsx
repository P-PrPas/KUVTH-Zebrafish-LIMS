// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { Imports } from "../src/pages/imports";

const job = {
  id: "job-1",
  status: "draft",
  inputKind: "xlsx",
  revision: 2,
  createdAt: "2024-01-01T00:00:00Z",
};
const requirements = {
  donorSources: ["AB"],
  sheetNames: ["V1Fish"],
  recordKinds: ["fish", "embryo_candidate", "legacy_lot"],
  ambiguousZeroRecords: ["V1Fish A2"],
  unresolvedIssueCount: 1,
  canConfirmFishSpecimens: true,
  canConfirmAggregate: true,
  aggregateWarningCount: 1,
  aggregateWarningPreview: ["Count exceeds total"],
  canConfirmEmbryos: true,
  embryoWarningCount: 1,
  embryoWarningPreview: ["Clock is uncertain"],
  canConfirmMixed: true,
};

function mockImportApi(status = "draft", ready = false, inputKind: "xlsx" | "csv_set" = "xlsx") {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://testserver").pathname.replace("/api/v1", "");
    const result = (() => {
      if (path === "/imports" && !init?.method) return { items: [{ ...job, status }] };
      if (path === "/imports/inspect")
        return inputKind === "xlsx"
          ? {
              inputKind,
              files: [{ name: "source.xlsx", sheets: ["V1Fish"] }],
            }
          : {
              inputKind,
              files: [
                {
                  name: "V1Fish.csv",
                  encoding: "utf-8-sig",
                  delimiter: ",",
                  preview: [["A", "B"]],
                },
              ],
            };
      if (path === "/imports" && init?.method === "POST") return { job: { ...job, status }, deferredFieldCount: 1 };
      if (path === "/imports/job-1")
        return {
          job: { ...job, status },
          files: [
            {
              id: "file-1",
              fileName: "source.xlsx",
              sha256: "1234567890abcdef",
              sizeBytes: 42,
            },
          ],
          recordCount: 1,
          issueCount: ready ? 0 : 1,
          deferredFieldCount: 1,
        };
      if (path === "/imports/job-1/records")
        return {
          items: [
            {
              id: "record-1",
              sheetName: "V1Fish",
              sourceLocator: "A2",
              recordKind: "fish",
              status: "draft",
              source: { A: 1, K: "CL1" },
              working: { A: 1, K: "CL1" },
              targetTable: "clone_fish",
              targetId: status === "committed" ? "fish-1" : null,
            },
          ],
        };
      if (path === "/imports/job-1/issues")
        return {
          items: ready
            ? []
            : [
                {
                  id: "issue-1",
                  recordId: "record-1",
                  sheetName: "V1Fish",
                  rowNo: 2,
                  sourceColumn: "L",
                  sourceValue: "unknown",
                  severity: "overridable",
                  code: "unknown_fish_status",
                  message: "Check fish status",
                  status: "open",
                },
              ],
        };
      if (path === "/imports/job-1/mapping-requirements")
        return ready
          ? {
              ...requirements,
              donorSources: [],
              sheetNames: [],
              ambiguousZeroRecords: [],
              unresolvedIssueCount: 0,
              aggregateWarningCount: 0,
              embryoWarningCount: 0,
            }
          : requirements;
      if (path === "/sites")
        return {
          items: [{ id: "site-1", code: "KU", timeZone: "Asia/Bangkok" }],
        };
      if (path === "/donor-cell-lines")
        return {
          items: [{ id: "donor-1", strain: "AB", preparation: "CHUNKS" }],
        };
      if (path === "/imports/job-1/fish-status")
        return {
          items: [
            {
              id: "fish-1",
              fishCode: "CL1",
              status: "UNKNOWN",
              lifeState: "UNKNOWN",
              disposition: "UNKNOWN",
              exitDate: null,
              rowVersion: 1,
            },
          ],
        };
      if (path === "/imports/job-1/historical-summary")
        return {
          stageCounts: [
            {
              stageLabel: "Day1",
              armType: "SCNT",
              sourceCount: 1,
              nTotal: 10,
              nAlive: 8,
              nNormal: null,
              nAbnormal: null,
              numerator: null,
              denominator: null,
            },
          ],
          observations: [
            {
              subjectType: "fish",
              stageLabel: "Day1",
              outcome: "ALIVE",
              timePrecision: "date",
              count: 1,
            },
          ],
        };
      if (path === "/imports/job-1/comparison")
        return {
          matchedFiles: [
            {
              currentFile: "source.xlsx",
              priorFile: "old.xlsx",
              priorJobId: "old-job",
              priorJobStatus: "committed",
              sha256: "1234567890abcdef",
            },
          ],
          records: [
            {
              recordId: "record-1",
              sheetName: "V1Fish",
              sourceLocator: "A2",
              recordKind: "fish",
              activeTargetId: "fish-1",
              previousJobId: null,
              previousRecordId: null,
              sameSourcePosition: true,
              sourceChanged: true,
              workingChanged: true,
              changedFieldCount: 1,
              changedFields: [{ field: "L", before: "unknown", after: "alive" }],
            },
          ],
        };
      if (path === "/imports/job-1/result")
        return {
          counts: [
            { entity: "experiment_batch", count: 1 },
            { entity: "injection_lot", count: 2 },
          ],
          total: 1,
          items: [{ kind: "batch", id: "batch-1", code: "B-RESULT" }],
        };
      if (path === "/imports/job-1/historical-structure")
        return {
          total: 1,
          items: [
            {
              id: "experiment-1",
              sourceSheet: "V1Raw",
              sourceKind: "SCNT",
              experimentDate: "2024-01-01",
              siteId: "site-1",
              recipientSource: "AB",
              eggCodeSource: "egg",
              groupSource: "group",
              csofSource: "CSOF",
              lots: [
                {
                  id: "lot-1",
                  lotNoSource: "1",
                  donorSource: "AB",
                  injectionSource: "needle",
                  activationLocalTime: "09:00",
                },
              ],
            },
          ],
        };
      if (path === "/imports/deferred-fields")
        return {
          total: 1,
          items: [
            {
              id: "field-1",
              jobId: "job-1",
              sheetName: "V1Fish",
              sourceLocator: "A2",
              sourceColumn: "Q",
              sourceValue: "value",
              status: "pending",
              targetTable: "clone_fish",
              targetId: "fish-1",
              targetFields: ["notes"],
              rowVersion: 1,
            },
          ],
        };
      if (path === "/imports/job-1/records/record-1/interpretation")
        return {
          interpretation: { fishCode: "CL1", observations: [{ day: 1 }] },
        };
      if (path === "/imports/job-1/confirm") return { fishCount: 1, specimenCount: 1 };
      return {};
    })();
    return new Response(JSON.stringify(result), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

it.each(["en", "th"] as const)("shows zero issues and records for an empty draft (%s)", async (language) => {
  const api = mockImportApi("draft", true);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const body = await (await api(input, init)).json();
    const path = new URL(String(input), "http://testserver").pathname;
    if (path.endsWith("/job-1")) Object.assign(body, { recordCount: 0, issueCount: 0 });
    if (path.endsWith("/records") || path.endsWith("/issues")) body.items = [];
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language={language} />));
  await openJob();
  const pagers = Array.from(document.querySelectorAll<HTMLElement>(".import-page__pager"));
  expect(pagers.some((pager) => pager.textContent?.includes(language === "en" ? "0 issues" : "0 ประเด็น"))).toBe(true);
  expect(pagers.some((pager) => pager.textContent?.includes(language === "en" ? "0 records" : "0 รายการ"))).toBe(true);
  for (const pager of pagers) {
    expect(pager.textContent).not.toContain("1–0");
    expect(Array.from(pager.querySelectorAll("button")).every((button) => button.disabled)).toBe(true);
  }
  root.unmount();
});

async function openJob() {
  await flush();
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>(".import-page__jobs button"))[0];
  await act(async () => {
    button.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function clickButton(label: string) {
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (candidate) => candidate.textContent === label,
  );
  expect(button, label).toBeDefined();
  await act(async () => {
    button?.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

it("validates and confirms system template jobs without legacy master mappings", async () => {
  sessionStorage.setItem("chronofish.operator_id", "operator-1");
  const api = mockImportApi("draft", true);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await api(input, init);
    const body = await response.json();
    if (String(input).includes("/mapping-requirements")) {
      Object.assign(body, {
        canConfirmTemplate: true,
        canConfirmMixed: false,
        canConfirmFishSpecimens: false,
        canConfirmEmbryos: false,
        canConfirmAggregate: false,
        recordKinds: ["schema:clone_fish"],
      });
    }
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  expect(document.querySelector<HTMLSelectElement>(".import-mode select")?.value).toBe("template");
  await clickButton("Validate all records");
  expect(api.mock.calls.some(([input]) => String(input).endsWith("/validate-template"))).toBe(true);
  expect(api.mock.calls.find(([input]) => String(input).endsWith("/validate-template"))?.[1]?.headers).toMatchObject({
    "X-Operator-Id": "operator-1",
  });
  await selectImportMethod("template");
  await clickButton("Confirm template import");
  expect(api.mock.calls.find(([input]) => String(input).endsWith("/confirm-template"))?.[1]?.headers).toMatchObject({
    "X-Operator-Id": "operator-1",
  });
  expect(
    api.mock.calls.some(
      ([input, init]) => String(input).endsWith("/confirm-template") && JSON.parse(String(init?.body)).revision === 2,
    ),
  ).toBe(true);
  root.unmount();
});

it.each(["th", "en"] as const)("explains that template validation needs an operator (%s)", async (language) => {
  const api = mockImportApi("draft", true);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const body = await (await api(input, init)).json();
    if (String(input).includes("/mapping-requirements")) body.canConfirmTemplate = true;
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language={language} />));
  await openJob();
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => item.textContent === (language === "th" ? "ตรวจสอบข้อมูลทั้งหมด" : "Validate all records"),
  );
  expect(button).toBeDefined();
  await act(async () => {
    button?.click();
    await Promise.resolve();
  });
  expect(document.querySelector('[role="alert"]')?.textContent).toContain(
    language === "th" ? "ต้องเลือกผู้ปฏิบัติงาน" : "Choose an operator",
  );
  expect(api.mock.calls.some(([input]) => String(input).endsWith("/validate-template"))).toBe(false);
  root.unmount();
});

async function selectImportMethod(mode: string) {
  await act(async () => {
    const select = document.querySelector<HTMLSelectElement>(".import-mode select")!;
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set?.call(select, mode);
    select.dispatchEvent(new Event("change", { bubbles: true }));
    document.querySelectorAll<HTMLButtonElement>(".import-stepper button")[3].click();
    await Promise.resolve();
  });
}

async function fill(control: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(control), "value")?.set;
  await act(async () => {
    setter?.call(control, value);
    control.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

it.each(["en", "th"] as const)(
  "reviews embryo interpretation, warning decisions and paginated source rows (%s)",
  async (language) => {
    const api = mockImportApi();
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await api(input, init);
      const body = await response.json();
      const url = String(input);
      if (url.endsWith("/imports/job-1")) body.recordCount = 51;
      if (url.includes("/records?") || url.endsWith("/records")) {
        body.items[0].recordKind = "embryo_candidate";
      }
      if (url.endsWith("/interpretation"))
        body.interpretation = {
          stageObservations: [{ stage: "2-cell" }],
          dailySurvival: [{ day: 1 }],
          counts: [1],
          controlCounts: [2],
        };
      if ((url.includes("/issues?") || url.endsWith("/issues")) && !init?.method) {
        body.items = [
          {
            ...body.items[0],
            id: "warning",
            recordId: null,
            rowNo: null,
            sourceColumn: null,
            sourceValue: null,
            severity: "warning",
            message: "Verify source layout",
          },
          { ...body.items[0], id: "closed", status: "corrected", severity: "blocking" },
        ];
      }
      return new Response(JSON.stringify(body));
    });
    const root = createRoot(document.body.appendChild(document.createElement("div")));
    await act(async () => root.render(<Imports language={language} />));
    await openJob();
    const issue = Array.from(document.querySelectorAll<HTMLElement>("article.import-page__item")).find((item) =>
      item.textContent?.includes("Verify source layout"),
    )!;
    expect(issue.querySelectorAll("input")).toHaveLength(1);
    await fill(issue.querySelector<HTMLInputElement>("input")!, "Reviewed original workbook");
    await act(async () => {
      issue.querySelector<HTMLButtonElement>("button")!.click();
      await Promise.resolve();
    });
    await flush();
    expect(
      api.mock.calls.some(
        ([input, init]) =>
          String(input).endsWith("/decision") && JSON.parse(String(init?.body)).decision === "dismissed",
      ),
    ).toBe(true);
    await clickButton(language === "en" ? "View interpretation" : "ดูความหมายที่ระบบอ่านได้");
    expect(document.body.textContent).toContain(language === "en" ? "Recorded embryo stages: 1" : "ระยะตัวอ่อนที่บันทึก: 1");
    const pager = Array.from(document.querySelectorAll<HTMLElement>(".import-page__pager")).at(-1)!;
    await act(async () => {
      pager.querySelectorAll<HTMLButtonElement>("button")[1].click();
      await Promise.resolve();
    });
    await flush();
    expect(api.mock.calls.some(([input]) => String(input).includes("offset=50"))).toBe(true);
    root.unmount();
  },
);

it.each(["en", "th"] as const)("archives summary-only sheets as references (%s)", async (language) => {
  const api = mockImportApi("draft", true);
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await api(input, init);
    const body = await response.json();
    if (String(input).endsWith("/mapping-requirements"))
      Object.assign(body, {
        recordKinds: ["reconciliation"],
        canConfirmFishSpecimens: false,
        canConfirmEmbryos: false,
        canConfirmAggregate: false,
      });
    if (String(input).endsWith("/comparison")) Object.assign(body, { matchedFiles: [], records: [] });
    if (String(input).endsWith("/confirm")) return new Response(JSON.stringify({ components: {} }));
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language={language} />));
  await openJob();
  const button = document.querySelector<HTMLButtonElement>(".import-page__mapping button")!;
  await act(async () => {
    button.click();
    await Promise.resolve();
  });
  await flush();
  expect(api.mock.calls.some(([input]) => String(input).endsWith("/confirm"))).toBe(true);
  expect(document.body.textContent).toContain(
    language === "en" ? "Summary sheets archived as references" : "เก็บชีตสรุปเป็นเอกสารอ้างอิงแล้ว",
  );
  root.unmount();
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

it("downloads the two v5 customer forms with their own filenames", async () => {
  const api = mockImportApi();
  const originalUrl = URL;
  vi.stubGlobal(
    "URL",
    class extends originalUrl {
      static createObjectURL = vi.fn(() => "blob:v5-template");
      static revokeObjectURL = vi.fn();
    },
  );
  const downloads: string[] = [];
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(this.download);
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await clickButton("Download experiment v5");
  await clickButton("Download registry v5");
  expect(downloads).toEqual(["experiment-template-v5.xlsx", "registry-template-v5.xlsx"]);
  expect(api.mock.calls.some(([input]) => String(input).endsWith("/imports/template?kind=experiment"))).toBe(true);
  expect(api.mock.calls.some(([input]) => String(input).endsWith("/imports/template?kind=registry"))).toBe(true);
  root.unmount();
  click.mockRestore();
});

it.each(["en", "th"] as const)(
  "expands historical counts and preserves evidence for fish disposition changes (%s)",
  async (language) => {
    const api = mockImportApi("committed");
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await api(input, init);
      const body = await response.json();
      if (String(input).endsWith("/historical-summary")) {
        body.stageCounts = Array.from({ length: 31 }, (_, index) => ({
          stageLabel: `Day${index}`,
          armType: null,
          nTotal: null,
          nAlive: null,
          nNormal: 2,
          nAbnormal: 1,
        }));
        body.observations = [
          { subjectType: "embryo", stageLabel: null, outcome: null, timePrecision: "date", count: 1 },
        ];
      }
      if (String(input).includes("/historical-structure")) {
        const experiment = body.items[0];
        Object.assign(experiment, {
          experimentDate: null,
          recipientSource: null,
          eggCodeSource: null,
          groupSource: null,
          csofSource: null,
        });
        Object.assign(experiment.lots[0], {
          lotNoSource: null,
          donorSource: null,
          injectionSource: null,
          activationLocalTime: null,
        });
      }
      return new Response(JSON.stringify(body));
    });
    const root = createRoot(document.body.appendChild(document.createElement("div")));
    await act(async () => root.render(<Imports language={language} />));
    await openJob();
    expect(document.body.textContent).toContain(language === "en" ? "Injection lots: 2" : "lot ฉีด: 2");
    expect(document.querySelector<HTMLAnchorElement>('a[href="/#batches"]')?.textContent).toBe("B-RESULT");
    expect(document.body.textContent).not.toContain("Day30");
    await clickButton(language === "en" ? "Show all" : "แสดงทั้งหมด");
    expect(document.body.textContent).toContain("Day30");
    await clickButton(language === "en" ? "Show less" : "แสดงน้อยลง");
    expect(document.body.textContent).not.toContain("Day30");
    const controls = document.querySelectorAll<HTMLSelectElement>(".import-page__status-row select");
    for (const status of ["ALIVE", "DEAD", "FROZEN", "DISCARDED", "UNKNOWN"]) {
      await act(async () => {
        controls[0].value = status;
        controls[0].dispatchEvent(new Event("change", { bubbles: true }));
      });
      expect(controls[1].value).toBe(status === "ALIVE" || status === "DEAD" ? status : "UNKNOWN");
      expect(controls[2].value).toBe(status === "FROZEN" || status === "DISCARDED" ? status : "NONE");
    }
    await act(async () => {
      controls[1].value = "DEAD";
      controls[1].dispatchEvent(new Event("change", { bubbles: true }));
      controls[2].value = "LOST";
      controls[2].dispatchEvent(new Event("change", { bubbles: true }));
    });
    await fill(document.querySelector<HTMLInputElement>(".import-page__status-row input[type='date']")!, "2026-04-29");
    await fill(
      document.querySelector<HTMLInputElement>(".import-page__status-row input:not([type='date'])")!,
      "Lab notebook evidence",
    );
    await clickButton(language === "en" ? "Save status" : "บันทึกสถานะ");
    const saved = api.mock.calls.find(([input]) => String(input).endsWith("/fish-status/fish-1"));
    expect(JSON.parse(String(saved?.[1]?.body))).toMatchObject({
      disposition: "LOST",
      exitDate: "2026-04-29",
      reason: "Lab notebook evidence",
      rowVersion: 1,
    });
    root.unmount();
  },
);

it("hides the historical summary when a committed job has no historical data", async () => {
  const api = mockImportApi("committed");
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const body = await (await api(input, init)).json();
    if (String(input).endsWith("/historical-summary"))
      return new Response(JSON.stringify({ stageCounts: [], observations: [] }));
    if (String(input).includes("/historical-structure")) return new Response(JSON.stringify({ total: 0, items: [] }));
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  expect(document.body.textContent).toContain("Import result: what this job created");
  expect(document.body.textContent).not.toContain("Historical data summary");
  root.unmount();
});

it("shows a reviewable import draft with source, issues, mapping, and deferred fields", async () => {
  const fetchMock = mockImportApi();
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  expect(document.body.textContent).toContain("Review duplicate sources and changes");
  expect(document.querySelector('.import-stepper button[aria-current="step"]')?.textContent).toContain("Mapping");
  const confirm = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (button) => button.textContent === "Confirm all selected sheets",
  )!;
  expect(confirm.hidden).toBe(true);
  await act(async () => {
    document.querySelectorAll<HTMLButtonElement>(".import-stepper button")[2].click();
    await new Promise((resolve) => requestAnimationFrame(resolve));
  });
  expect(document.activeElement).toBe(document.querySelector('.import-stepper button[aria-current="step"]'));
  expect(document.querySelector('.import-stepper button[aria-current="step"]')?.textContent).toContain("Issues");
  expect(document.querySelector<HTMLDetailsElement>(".import-source-details")?.open).toBe(false);
  await act(async () => document.querySelectorAll<HTMLButtonElement>(".import-stepper button")[3].click());
  expect(confirm.hidden).toBe(false);
  expect(confirm.disabled).toBe(true);
  await act(async () => document.querySelectorAll<HTMLButtonElement>(".import-stepper button")[2].click());
  expect(document.body.textContent).toContain("Confirm all selected sheets");
  expect(document.body.textContent).toContain("Check fish status");
  const interpretation = Array.from(document.querySelectorAll("button")).find(
    (button) => button.textContent === "View interpretation",
  );
  await act(async () => {
    interpretation?.click();
    await Promise.resolve();
  });
  expect(document.body.textContent).toContain("Interpreted values");
  const deferred = Array.from(document.querySelectorAll("button")).find(
    (button) => button.textContent === "Deferred fields",
  );
  await act(async () => {
    deferred?.click();
    await Promise.resolve();
  });
  expect(document.body.textContent).toContain("Source values awaiting field mapping");
  expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining("/imports/deferred-fields"), expect.anything());
  const deferredReason = document.querySelectorAll<HTMLInputElement>(".import-page__deferred-edit input")[1];
  await fill(deferredReason, "Add researcher notes");
  await clickButton("Apply value");
  expect(document.body.textContent).toContain("Deferred source value applied");
  expect(document.querySelector(".member-toast--success strong")?.textContent).toContain(
    "Deferred source value applied",
  );
  expect(document.querySelector("p.import-page__notice")).toBeNull();
  root.unmount();
});

it("keeps readiness and confirmation aligned until all mappings and reasons are complete", async () => {
  const api = mockImportApi();
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await api(input, init);
    const body = await response.json();
    if (String(input).endsWith("/mapping-requirements")) body.unresolvedIssueCount = 0;
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  await selectImportMethod("mixed");
  const confirm = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (button) => button.textContent === "Confirm all selected sheets",
  )!;
  expect(document.querySelector(".import-review-summary--pending")).not.toBeNull();
  expect(confirm.disabled).toBe(true);
  const mappingLink = Array.from(document.querySelectorAll<HTMLLIElement>(".import-checklist li"))
    .find((row) => row.textContent?.includes("locations mapped"))!
    .querySelector<HTMLButtonElement>("button")!;
  await act(async () => mappingLink.click());
  expect(document.querySelector('.import-stepper [aria-current="step"]')?.textContent).toContain("Mapping");
  await act(async () => {
    const controls = document.querySelectorAll<HTMLSelectElement>(".import-page__mapping:not([hidden]) > label select");
    ["site-1", "donor-1"].forEach((value, index) => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set?.call(controls[index], value);
      controls[index].dispatchEvent(new Event("change", { bubbles: true }));
    });
  });
  await selectImportMethod("mixed");
  for (const key of ["zero", "aggregate", "embryos"]) {
    const labels = { zero: "ambiguous zero", aggregate: "count warnings", embryos: "embryo warnings" };
    const row = Array.from(document.querySelectorAll<HTMLLIElement>(".import-checklist li")).find((item) =>
      item.textContent?.includes(labels[key as keyof typeof labels]),
    )!;
    await act(async () => {
      row.querySelector<HTMLButtonElement>("button")!.click();
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    expect((document.activeElement as HTMLTextAreaElement).dataset.importReason).toBe(key);
    await fill(document.activeElement as HTMLTextAreaElement, "Verified against source records");
  }
  expect(document.querySelector(".import-review-summary--ready")).not.toBeNull();
  expect(document.querySelector(".import-readiness")?.textContent).toBe("Ready to confirm import");
  expect(confirm.disabled).toBe(false);
  expect(api.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  root.unmount();
});

it("clears typed audit reasons when another job is opened and shows a failed page turn", async () => {
  const api = mockImportApi();
  let failPages = false;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (failPages && path.includes("offset=50"))
      return new Response(JSON.stringify({ error: { message: "Too many requests" } }), { status: 429 });
    const second = path.includes("/job-2");
    const body = await (await api(path.replace("/job-2", "/job-1"), init)).json();
    if (path.endsWith("/imports")) body.items.push({ ...job, id: "job-2" });
    if (/\/job-\d$/.test(path))
      Object.assign(body, { issueCount: 60, job: { ...body.job, id: second ? "job-2" : "job-1" } });
    return new Response(JSON.stringify(body));
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  const reasons = () => Array.from(document.querySelectorAll<HTMLTextAreaElement>("[data-import-reason]"));
  expect(new Set(reasons().map((field) => field.dataset.importReason))).toEqual(
    new Set(["zero", "aggregate", "embryos"]),
  );
  for (const field of reasons()) await fill(field, "Reason for the first job");
  const jobs = Array.from(document.querySelectorAll<HTMLButtonElement>("button[aria-current='true']"));
  await act(async () => (jobs.at(-1)!.nextElementSibling as HTMLButtonElement).click());
  await flush();
  expect(reasons().map((field) => field.value)).toEqual(reasons().map(() => ""));

  failPages = true;
  const next = Array.from(document.querySelectorAll<HTMLButtonElement>(".import-page__pager button")).filter(
    (button) => button.textContent === "→" && !button.disabled,
  );
  expect(next).toHaveLength(1);
  await act(async () => next[0].click());
  await flush();
  expect(document.body.textContent).toContain("Too many requests");
  root.unmount();
});

it("shows committed fish status and guarded rollback actions", async () => {
  const fetchMock = mockImportApi("committed");
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  expect(document.body.textContent).toContain("Review imported fish status");
  expect(document.body.textContent).toContain("Source experiments and lots");
  expect(document.body.textContent).toContain("Check and revert job");
  await fill(
    document.querySelector<HTMLInputElement>(".import-page__status-row input:not([type='date'])")!,
    "Lab notebook",
  );
  await clickButton("Save status");
  await fill(
    document.querySelector<HTMLTextAreaElement>(".import-page__mapping .import-page__warning textarea")!,
    "Wrong file",
  );
  await clickButton("Check and revert job");
  expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/revert"))).toBe(true);
  root.unmount();
});

it("allows a committed v5 template to be reverted with a reason", async () => {
  const api = mockImportApi("committed", true);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await api(input, init);
    const body = await response.json();
    if (String(input).includes("/mapping-requirements")) body.canConfirmTemplate = true;
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => item.textContent === "Check and revert job",
  )!;
  expect(button.closest("[hidden]")).toBeNull();
  expect(button.parentElement?.textContent).toContain("codes may remain reserved after revert");
  expect(button.disabled).toBe(true);
  await fill(button.parentElement!.querySelector<HTMLTextAreaElement>("textarea")!, "Wrong source file");
  await clickButton("Check and revert job");
  expect(
    api.mock.calls.some(
      ([input, init]) =>
        String(input).endsWith("/revert") && JSON.parse(String(init?.body)).reason === "Wrong source file",
    ),
  ).toBe(true);
  root.unmount();
});

it("keeps a successful template commit distinct from a failed refresh and retries reads only", async () => {
  sessionStorage.setItem("chronofish.operator_id", "operator-1");
  const api = mockImportApi("draft", true);
  let committed = false;
  let failRefresh = true;
  let confirmCount = 0;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://testserver").pathname;
    if (path.endsWith("/confirm-template")) {
      committed = true;
      confirmCount += 1;
      return new Response(JSON.stringify({ recordCount: 1, revision: 3, status: "committed" }));
    }
    if (committed && failRefresh && path.endsWith("/job-1")) {
      return new Response(JSON.stringify({ error: { message: "Rate limited" } }), { status: 429 });
    }
    const body = await (await api(input, init)).json();
    if (path.endsWith("/mapping-requirements")) body.canConfirmTemplate = true;
    if (committed && path.endsWith("/job-1")) Object.assign(body.job, { status: "committed", revision: 3 });
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  await selectImportMethod("template");
  await clickButton("Confirm template import");
  expect(document.body.textContent).toContain("Import succeeded, but the latest results could not be loaded");
  expect(document.querySelector(".import-page")?.getAttribute("data-step")).toBe("5");
  failRefresh = false;
  await clickButton("Retry loading results");
  expect(document.body.textContent).not.toContain("Import succeeded, but the latest results could not be loaded");
  expect(document.body.textContent).toContain("Check and revert job");
  expect(confirmCount).toBe(1);
  root.unmount();
});

it("keeps a successful confirm distinct from a failed refresh and retries reads only", async () => {
  const api = mockImportApi("draft", true);
  let committed = false;
  let failRefresh = true;
  let confirmCount = 0;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://testserver").pathname;
    if (path.endsWith("/confirm")) {
      committed = true;
      confirmCount += 1;
      return new Response(JSON.stringify({ fishCount: 1, specimenCount: 1, revision: 3 }));
    }
    if (committed && failRefresh && path.endsWith("/imports")) {
      return new Response(JSON.stringify({ error: { message: "Rate limited" } }), { status: 429 });
    }
    const body = await (await api(input, init)).json();
    if (committed && path.endsWith("/job-1")) Object.assign(body.job, { status: "committed", revision: 3 });
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  await clickButton("Confirm all selected sheets");
  expect(document.body.textContent).toContain("Imported 1 fish and 1 specimens.");
  expect(document.body.textContent).toContain("Import succeeded, but the latest results could not be loaded");
  failRefresh = false;
  await clickButton("Retry loading results");
  expect(document.body.textContent).not.toContain("Import succeeded, but the latest results could not be loaded");
  expect(confirmCount).toBe(1);
  root.unmount();
});

it("shows the server conflict when a template rollback has later dependencies", async () => {
  const api = mockImportApi("committed", true);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/revert")) {
      return new Response(JSON.stringify({ error: { message: "Fish has newer observations" } }), { status: 409 });
    }
    const response = await api(input, init);
    const body = await response.json();
    if (String(input).includes("/mapping-requirements")) body.canConfirmTemplate = true;
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => item.textContent === "Check and revert job",
  )!;
  await fill(button.parentElement!.querySelector<HTMLTextAreaElement>("textarea")!, "Wrong source file");
  await clickButton("Check and revert job");
  expect(document.querySelector('[role="alert"]')?.textContent).toContain("Fish has newer observations");
  expect(document.body.textContent).not.toContain("Import reverted.");
  root.unmount();
});

it("keeps a successful revert distinct from a failed refresh", async () => {
  const api = mockImportApi("committed", true);
  let reverted = false;
  let revertCount = 0;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://testserver").pathname;
    if (path.endsWith("/revert")) {
      reverted = true;
      revertCount += 1;
      return new Response(JSON.stringify({ status: "reverted", revision: 3 }));
    }
    if (reverted && path.endsWith("/job-1")) {
      return new Response(JSON.stringify({ error: { message: "Rate limited" } }), { status: 429 });
    }
    const body = await (await api(input, init)).json();
    if (path.endsWith("/mapping-requirements")) body.canConfirmTemplate = true;
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => item.textContent === "Check and revert job",
  )!;
  await fill(button.parentElement!.querySelector<HTMLTextAreaElement>("textarea")!, "Wrong source file");
  await clickButton("Check and revert job");
  expect(document.body.textContent).toContain("Revert succeeded, but the latest results could not be loaded");
  expect(document.body.textContent).toContain("This job was reverted");
  expect(document.querySelector(".import-page__warning textarea")).toBeNull();
  expect(revertCount).toBe(1);
  root.unmount();
});

it("inspects an XLSX, creates a draft, and exercises review decisions", async () => {
  const fetchMock = mockImportApi();
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(fileInput, "files", {
    configurable: true,
    value: [new File(["source"], "source.xlsx")],
  });
  await act(async () => fileInput.dispatchEvent(new Event("change", { bubbles: true })));
  await clickButton("Inspect files");
  const sheetChoice = document.querySelector<HTMLInputElement>('fieldset input[type="checkbox"]')!;
  await act(async () => sheetChoice.click());
  await clickButton("Create draft");
  expect(document.body.textContent).toContain("Draft saved");
  expect(
    fetchMock.mock.calls.some(([input, init]) => String(input).endsWith("/imports") && init?.method === "POST"),
  ).toBe(true);
  await clickButton("Edit values");
  const editReason = Array.from(document.querySelectorAll<HTMLInputElement>(".import-page__comparison input"))[0];
  await fill(editReason, "Correct source row");
  await clickButton("Save");
  expect(document.body.textContent).toContain("Edit saved");
  const issue = Array.from(document.querySelectorAll<HTMLElement>("article.import-page__item")).find((item) =>
    item.textContent?.includes("Check fish status"),
  )!;
  const inputs = issue.querySelectorAll<HTMLInputElement>("input");
  await fill(inputs[1], "Reviewed against workbook");
  await fill(inputs[2], "Alive");
  await clickButton("Apply and validate cell");
  expect(document.body.textContent).toContain("Cell corrected");
  const refreshedIssue = Array.from(document.querySelectorAll<HTMLElement>("article.import-page__item")).find((item) =>
    item.textContent?.includes("Check fish status"),
  )!;
  await act(async () => refreshedIssue.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  const bulkSection = Array.from(document.querySelectorAll<HTMLElement>(".import-page__mapping")).find((section) =>
    section.textContent?.includes("Bypass several issues on this page"),
  )!;
  await fill(bulkSection.querySelector<HTMLTextAreaElement>("textarea")!, "Source status cannot be confirmed");
  await clickButton("Bypass 1 selected");
  expect(document.body.textContent).toContain("Bypassed 1 issues");
  root.unmount();
});

it("confirms each supported draft type through the guarded actions", async () => {
  const fetchMock = mockImportApi("draft", true);
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  await openJob();
  for (const [mode, label] of [
    ["mixed", "Confirm all selected sheets"],
    ["fish", "Confirm entire job"],
    ["embryos", "Confirm entire embryo job"],
    ["aggregate", "Confirm entire count job"],
  ]) {
    const select = document.querySelector<HTMLSelectElement>(".import-mode select")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set?.call(select, mode);
      select.dispatchEvent(new Event("change", { bubbles: true }));
      document.querySelectorAll<HTMLButtonElement>(".import-stepper button")[3].click();
      await Promise.resolve();
    });
    await clickButton(label);
  }
  expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/confirm")).length).toBe(4);
  root.unmount();
});

it("renders the draft and deferred review in Thai", async () => {
  mockImportApi();
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="th" />));
  await openJob();
  expect(document.querySelectorAll(".import-page__mapping").length).toBeGreaterThan(2);
  await act(async () => {
    document.querySelectorAll<HTMLButtonElement>(".import-page__tabs button")[1].click();
    await Promise.resolve();
  });
  expect(document.querySelectorAll(".import-page__deferred-edit")).toHaveLength(1);
  root.unmount();
});

it("renders committed summaries and fish status in Thai", async () => {
  mockImportApi("committed");
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="th" />));
  await openJob();
  expect(document.querySelectorAll(".import-page__status-row")).toHaveLength(1);
  expect(document.querySelectorAll(".import-page__experiment")).toHaveLength(1);
  root.unmount();
});

it("inspects separate CSV sheets and sends the selected source options", async () => {
  const fetchMock = mockImportApi("draft", false, "csv_set");
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="en" />));
  const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(fileInput, "files", {
    configurable: true,
    value: [new File(["A,B"], "V1Fish.csv")],
  });
  await act(async () => fileInput.dispatchEvent(new Event("change", { bubbles: true })));
  await clickButton("Inspect files");
  expect(document.body.textContent).toContain("Source sheet name");
  expect(document.body.textContent).toContain("A | B");
  const include = document.querySelector<HTMLInputElement>('.import-page__csv input[type="checkbox"]')!;
  await act(async () => include.click());
  await fill(document.querySelector<HTMLInputElement>(".import-page__csv input:not([type='checkbox'])")!, "Duplicate");
  expect(document.querySelector<HTMLButtonElement>(".import-page__panel button:last-of-type")?.disabled).toBe(true);
  await act(async () => include.click());
  await clickButton("Create draft");
  const create = fetchMock.mock.calls.find(
    ([input, init]) => String(input).endsWith("/imports") && init?.method === "POST",
  );
  const form = create?.[1]?.body as FormData;
  expect(JSON.parse(String(form.get("selection")))).toEqual({
    files: [
      {
        include: true,
        sheetName: "V1Fish",
        encoding: "utf-8-sig",
        delimiter: ",",
        ignoreReason: "Duplicate",
      },
    ],
  });
  root.unmount();
});

it("shows the CSV source choices in Thai", async () => {
  mockImportApi("draft", false, "csv_set");
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language="th" />));
  const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(fileInput, "files", {
    configurable: true,
    value: [new File(["A,B"], "V1Fish.csv")],
  });
  await act(async () => fileInput.dispatchEvent(new Event("change", { bubbles: true })));
  await act(async () => {
    Array.from(document.querySelectorAll<HTMLButtonElement>(".import-page__panel button"))
      .find((button) => button.textContent === "ตรวจไฟล์")!
      .click();
    await Promise.resolve();
  });
  expect(document.querySelectorAll(".import-page__csv")).toHaveLength(1);
  root.unmount();
});

it.each(["en", "th"] as const)("keeps a missing embryo identity editable and blocks bypass (%s)", async (language) => {
  const api = mockImportApi();
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await api(input, init);
    if (String(input).includes("/issues") && !init?.method) {
      const body = await response.json();
      body.items[0] = {
        ...body.items[0],
        severity: "blocking",
        code: "embryo_incomplete",
        sourceColumn: "AJ",
        sourceValue: "",
        message: "Source embryo number is missing",
      };
      return new Response(JSON.stringify(body));
    }
    if (String(input).endsWith("/correct-cell")) {
      return new Response(
        JSON.stringify({
          error: {
            code: "invalid_correction",
            message: "Source embryo number is missing",
          },
        }),
        { status: 409 },
      );
    }
    return response;
  });
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language={language} />));
  await openJob();
  const issue = Array.from(document.querySelectorAll<HTMLElement>("article.import-page__item")).find((item) =>
    item.textContent?.includes("Source embryo number is missing"),
  )!;
  expect(issue.querySelector('input[type="checkbox"]')).toBeNull();
  expect(issue.querySelectorAll("button")).toHaveLength(2);
  const inputs = issue.querySelectorAll<HTMLInputElement>("input");
  await fill(inputs[0], "Verified lab notebook");
  await fill(inputs[1], "invalid");
  await act(async () => {
    issue.querySelector<HTMLButtonElement>("button")!.click();
    await Promise.resolve();
  });
  await flush();
  expect(document.body.textContent).toContain("Source embryo number is missing");
  expect(
    api.mock.calls.some(
      ([input, init]) => String(input).endsWith("/correct-cell") && JSON.parse(String(init?.body)).revision === 2,
    ),
  ).toBe(true);
  root.unmount();
});

it.each(["en", "th"] as const)("renders all guarded confirmation paths in %s", async (language) => {
  const api = mockImportApi("draft", true);
  vi.stubGlobal(
    "confirm",
    vi.fn(() => true),
  );
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  await act(async () => root.render(<Imports language={language} />));
  await openJob();
  // Re-query each time: a successful confirm now marks the job committed before the reload restores the mock's draft.
  const confirmButtons = () =>
    Array.from(document.querySelectorAll<HTMLButtonElement>(".import-page__mapping button")).filter((button) =>
      button.textContent?.includes(language === "en" ? "Confirm" : "ยืนยัน"),
    );
  expect(confirmButtons()).toHaveLength(4);
  for (const index of [0, 1, 2, 3]) {
    await selectImportMethod(["mixed", "fish", "embryos", "aggregate"][index]);
    await act(async () => {
      confirmButtons()[index].click();
      await Promise.resolve();
    });
    await flush();
  }
  expect(api.mock.calls.filter(([input]) => String(input).endsWith("/confirm")).length).toBe(4);
  root.unmount();
});

it.each(["mixed", "fish", "embryos", "aggregate"])(
  "shows stale revision errors from the %s confirmation without claiming success",
  async (mode) => {
    const api = mockImportApi("draft", true);
    vi.stubGlobal(
      "confirm",
      vi.fn(() => true),
    );
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/confirm")
        ? new Response(
            JSON.stringify({
              error: {
                code: "revision_conflict",
                message: "Draft changed; reload before confirming",
              },
            }),
            { status: 409 },
          )
        : api(input, init),
    );
    const root = createRoot(document.body.appendChild(document.createElement("div")));
    await act(async () => root.render(<Imports language="en" />));
    await openJob();
    const labels: Record<string, string> = {
      mixed: "Confirm all selected sheets",
      fish: "Confirm entire job",
      embryos: "Confirm entire embryo job",
      aggregate: "Confirm entire count job",
    };
    await selectImportMethod(mode);
    await clickButton(labels[mode]);
    expect(document.body.textContent).toContain("Draft changed; reload before confirming");
    root.unmount();
  },
);
