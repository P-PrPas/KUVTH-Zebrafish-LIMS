// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Master, MasterCatalog } from "../src/pages/master";
import { text } from "../src/types";
import { withoutIndexedDB } from "./helpers";

describe("master data form", () => {
  beforeEach(() => {
    withoutIndexedDB();
    sessionStorage.setItem("chronofish.operator_id", "operator-1");
  });
  afterEach(() => {
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("blocks an empty required master field before submission", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ items: [] }))),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<Master t={text.en} />);
      await Promise.resolve();
    });

    const form = document.querySelector<HTMLFormElement>(".master-catalog form");
    const create = form?.closest<HTMLDetailsElement>("details");
    expect(create?.open).toBe(false);
    await act(async () => {
      if (create) create.open = true;
    });
    expect(form?.checkValidity()).toBe(false);
    expect(document.querySelectorAll('.admin-toolbar [aria-pressed="true"]')).toHaveLength(1);
    root.unmount();
  });

  it("recovers from master loading and queued-write failures", async () => {
    let rejectOperators: (error: Error) => void = () => undefined;
    let operatorRequests = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (!String(input).endsWith("/operators")) return new Response(JSON.stringify({ items: [] }));
        operatorRequests += 1;
        if (operatorRequests === 1)
          return new Promise<Response>((_resolve, reject) => {
            rejectOperators = reject;
          });
        return new Response(JSON.stringify({ items: [{ id: "operator-1", name: "Operator A" }] }));
      }),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    act(() => root.render(<MasterCatalog />));

    expect(document.querySelector('[role="status"]')?.textContent).toContain("Loading");
    await act(async () => {
      rejectOperators(new Error("Network unavailable"));
      await Promise.resolve();
    });
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("Network unavailable");

    const retry = Array.from(document.querySelectorAll("button")).find((button) => button.textContent === "Retry");
    await act(async () => {
      retry?.click();
      await Promise.resolve();
    });
    expect(document.body.textContent).toContain("Operator A");
    expect(operatorRequests).toBe(2);

    await act(async () => {
      window.dispatchEvent(
        new CustomEvent("chronofish:queue-rejected", {
          detail: { path: "/operators/operator-1", lastError: "Operator changed on the server" },
        }),
      );
      await Promise.resolve();
    });
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("Operator changed on the server");
    expect(operatorRequests).toBe(3);
    root.unmount();
  });

  it("retries a failed master-data read on reconnect", async () => {
    let online = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (!online) throw new TypeError("Failed to fetch");
        return new Response(
          JSON.stringify({
            items: String(input).endsWith("/operators") ? [{ id: "op", name: "Recovered operator" }] : [],
          }),
        );
      }),
    );
    const root = createRoot(document.body.appendChild(document.createElement("div")));
    await act(async () => {
      root.render(<MasterCatalog />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("Failed to fetch");
    online = true;
    await act(async () => {
      window.dispatchEvent(new Event("online"));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.body.textContent).toContain("Recovered operator");
    expect(document.querySelector('[role="alert"]')).toBeNull();
    root.unmount();
  });

  it("renders every configured resource with its allowed enum fields", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ items: [{ id: "site-1", code: "KU", active: true }] }))),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<MasterCatalog t={text.en} />);
      await Promise.resolve();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    const expected = [
      ["Operators", ["Name"]],
      ["Donor cells", ["Strain"]],
      ["Recipient egg breeds", ["Breed", "Manage lots"]],
      ["Egg holding medium", ["Medium name", "Manage lots"]],
      ["Treatment groups", ["Code", "Name", "Arm type"]],
      ["Fish boxes", ["Box code", "Site ID"]],
    ];
    for (const [tab, fields] of expected) {
      await act(async () => {
        Array.from(document.querySelectorAll(".admin-toolbar button"))
          .find((button) => button.textContent === tab)
          ?.click();
        await Promise.resolve();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      for (const field of fields) expect(document.body.textContent).toContain(field);
    }
    expect(Array.from(document.querySelectorAll("option")).map((option) => option.textContent)).toEqual(
      expect.arrayContaining(["Select", "KU"]),
    );
    root.unmount();
  });

  it("lists breed names once and only shows dates and identifiers in lot management", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const items = String(input).includes("/recipient-egg-breeds")
          ? [
              { id: "tab", code: "TAB Taiwan" },
              { id: "lf", code: "Long Fin" },
            ]
          : String(input).includes("/recipient-egg-lots")
            ? [{ id: "lot", breedId: "tab", label: "E1_2025-09-30" }]
            : [];
        return new Response(JSON.stringify({ items }));
      }),
    );
    const element = document.body.appendChild(document.createElement("div"));
    const root = createRoot(element);
    await act(async () => root.render(<MasterCatalog />));
    async function click(name: string) {
      await act(async () => {
        Array.from(element.querySelectorAll("button"))
          .find((button) => button.textContent === name)!
          .click();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    }
    await click("Recipient egg breeds");
    expect(Array.from(element.querySelectorAll(".list-row strong"), (el) => el.textContent)).toEqual([
      "TAB Taiwan",
      "Long Fin",
    ]);
    expect(element.textContent).not.toContain("E1_2025-09-30");
    expect(element.querySelectorAll("form input")).toHaveLength(1);
    await click("Manage lots");
    expect(element.textContent).toContain("E1_2025-09-30");
    const select = element.querySelector("form select") as HTMLSelectElement;
    expect(Array.from(select.options, (item) => item.value)).toEqual(["", "tab", "lf"]);
    await act(async () => root.unmount());
  });

  it("lists strains once and writes batch changes against the selected batch", async () => {
    const strains = [
      { id: "strain-ab", code: "AB", active: true },
      { id: "strain-tu", code: "TU", active: true },
    ];
    const batch = { strainId: "strain-ab", strain: "AB", preparation: "CHUNKS", preservation: "FRESH" };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "https://example.com");
      if (init?.method) return new Response(JSON.stringify({ id: "written" }));
      if (url.pathname.endsWith("/donor-strains")) return new Response(JSON.stringify({ items: strains }));
      if (url.pathname.endsWith("/donor-cell-lines")) {
        return new Response(
          JSON.stringify(
            url.searchParams.has("cursor")
              ? { items: [{ ...batch, id: "batch-2", batchCode: "Second" }] }
              : {
                  items: [
                    { ...batch, id: "batch-1", batchCode: "First" },
                    { ...batch, strainId: "strain-tu", strain: "TU", id: "batch-3", batchCode: "Other strain" },
                  ],
                  nextCursor: "2",
                },
          ),
        );
      }
      return new Response(JSON.stringify({ items: [] }));
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("confirm", () => true);
    const element = document.body.appendChild(document.createElement("div"));
    const root = createRoot(element);
    const click = async (name: string, within: ParentNode = element) => {
      const button = Array.from(within.querySelectorAll("button")).find((item) => item.textContent === name);
      expect(button).toBeDefined();
      await act(async () => {
        button?.click();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    };
    await act(async () => root.render(<MasterCatalog />));
    await click("Donor cells");
    const strainRows = Array.from(element.querySelectorAll(".list-row"));
    expect(strainRows.map((row) => row.querySelector("strong")?.textContent)).toEqual(["AB", "TU"]);
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/donor-cell-lines"))).toBe(false);
    await click("Manage batches", strainRows[0]);
    const batchRows = Array.from(element.querySelectorAll(".list-row"));
    expect(batchRows.map((row) => row.querySelector("strong")?.textContent)).toEqual(["First", "Second"]);
    const create = element.querySelector<HTMLFormElement>(".master-catalog__content form")!;
    expect(create.textContent).toContain("Types of Specimen");
    expect(create.textContent).toContain("Preservation");
    expect(create.textContent).toContain("Cryovial / sample detail");
    const setInput = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    const setSelect = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
    const submit = async (form: HTMLFormElement) => {
      await act(async () => {
        form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    };
    await act(async () => {
      const [preparation, preservation] = create.querySelectorAll("select");
      setSelect?.call(preparation, "DISSOCIATED");
      preparation.dispatchEvent(new Event("change", { bubbles: true }));
      setSelect?.call(preservation, "CRYOPRESERVED");
      preservation.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await submit(create);
    await click("Edit", batchRows[0]);
    const edit = element.querySelector<HTMLFormElement>(".master-catalog__content > form")!;
    const batchCode = edit.querySelector("input")!;
    await act(async () => {
      setInput?.call(batchCode, "Renamed batch");
      batchCode.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await submit(edit);
    await click("Inactivate", batchRows[1]);
    await click("Reactivate", batchRows[1]);
    const writes = fetchMock.mock.calls
      .filter(([, init]) => init?.method)
      .map(([input, init]) => [
        new URL(String(input), "https://example.com").pathname.split("/").slice(3).join("/"),
        init?.method,
        JSON.parse(String(init?.body)),
      ]);
    expect(writes).toEqual([
      [
        "donor-cell-lines",
        "POST",
        { strainId: "strain-ab", preparation: "DISSOCIATED", preservation: "CRYOPRESERVED" },
      ],
      [
        "donor-cell-lines/batch-1",
        "PATCH",
        { batchCode: "Renamed batch", preparation: "CHUNKS", preservation: "FRESH", sampleInfo: null },
      ],
      ["donor-cell-lines/batch-2", "PATCH", { active: false }],
      ["donor-cell-lines/batch-2", "PATCH", { active: true }],
    ]);
    await click("Back to strains");
    expect(element.querySelectorAll(".list-row")).toHaveLength(2);
    await act(async () => root.unmount());
  });

  it("uses the requested Thai donor-cell and egg-medium labels and lot format", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ items: [] }))),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<MasterCatalog t={text.th} />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    const tabs = Array.from(document.querySelectorAll(".admin-toolbar button"));
    expect(tabs.map((button) => button.textContent)).toContain("เซลล์ผู้ให้");
    const mediumTab = tabs.find((button) => button.textContent === "อาหารเลี้ยงไข่ (Egg holding medium)");
    expect(mediumTab).toBeTruthy();
    await act(async () => {
      mediumTab?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.body.textContent).toContain("ชื่ออาหารเลี้ยงไข่");
    expect(document.body.textContent).not.toContain("YYYY-NN");
    await act(async () => {
      Array.from(document.querySelectorAll("button"))
        .find((button) => button.textContent === "จัดการล็อต")
        ?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.body.textContent).toContain("รูปแบบตามบรีฟ: [ชื่อ medium] YYYY-NN");
    root.unmount();
  });

  it("creates, edits, and retires a lab site through its audited mutation paths", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path.endsWith("/sites") && !init?.method)
        return new Response(
          JSON.stringify({
            items: [{ id: "site-1", code: "KU", name: "KUVTH", timeZone: "Asia/Bangkok", active: true }],
          }),
        );
      return new Response(JSON.stringify({ id: "ok" }));
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal(
      "confirm",
      vi.fn(() => true),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<Master t={text.en} />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    const siteForm = document.querySelector(".admin-layout > section form") as HTMLFormElement;
    const [code, name, timeZone] = Array.from(siteForm.querySelectorAll("input")) as HTMLInputElement[];
    await act(async () => {
      setValue?.call(code, "VET");
      code.dispatchEvent(new Event("input", { bubbles: true }));
      setValue?.call(name, "Veterinary Lab");
      name.dispatchEvent(new Event("input", { bubbles: true }));
      setValue?.call(timeZone, "Asia/Bangkok");
      timeZone.dispatchEvent(new Event("input", { bubbles: true }));
      siteForm.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const create = fetchMock.mock.calls.find(
      ([input, init]) => String(input).endsWith("/sites") && init?.method === "POST",
    );
    expect(JSON.parse(String(create?.[1]?.body))).toEqual({
      code: "VET",
      name: "Veterinary Lab",
      timeZone: "Asia/Bangkok",
    });
    expect(document.body.textContent).toContain("Saved");

    const siteRow = Array.from(document.querySelectorAll(".admin-layout > section .list-row")).find((row) =>
      row.textContent?.includes("KUVTH"),
    ) as HTMLElement;
    await act(async () => {
      Array.from(siteRow.querySelectorAll("button"))
        .find((button) => button.textContent === "Edit")
        ?.click();
      await Promise.resolve();
    });
    const editForm = Array.from(document.querySelectorAll("form")).find((form) =>
      form.textContent?.includes("Editing code"),
    ) as HTMLFormElement;
    const editName = editForm.querySelectorAll("input")[1] as HTMLInputElement;
    await act(async () => {
      setValue?.call(editName, "KUVTH Updated");
      editName.dispatchEvent(new Event("input", { bubbles: true }));
      editForm.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      fetchMock.mock.calls.some(([input, init]) => String(input).endsWith("/sites/site-1") && init?.method === "PATCH"),
    ).toBe(true);

    await act(async () => {
      Array.from(siteRow.querySelectorAll("button"))
        .find((button) => button.textContent === "Inactivate")
        ?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      fetchMock.mock.calls.filter(
        ([input, init]) => String(input).endsWith("/sites/site-1") && init?.method === "PATCH",
      ),
    ).toHaveLength(2);
    expect(siteRow.textContent).toContain("inactive");
    root.unmount();
  });

  it("creates a treatment group using its enum and site-backed catalog controls", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/treatment-groups") && init?.method === "POST")
        return new Response(JSON.stringify({ id: "treatment-1" }));
      if (String(input).endsWith("/sites"))
        return new Response(JSON.stringify({ items: [{ id: "site-1", code: "KU" }] }));
      return new Response(JSON.stringify({ items: [] }));
    });
    vi.stubGlobal("fetch", fetchMock);
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<MasterCatalog t={text.en} />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await act(async () => {
      Array.from(document.querySelectorAll(".admin-toolbar button"))
        .find((button) => button.textContent === "Treatment groups")
        ?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const form = document.querySelector(".master-catalog form") as HTMLFormElement;
    const [code, name] = Array.from(form.querySelectorAll("input")) as HTMLInputElement[];
    const arm = form.querySelector("select") as HTMLSelectElement;
    const setInput = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    const setSelect = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
    await act(async () => {
      setInput?.call(code, "SCNT");
      code.dispatchEvent(new Event("input", { bubbles: true }));
      setInput?.call(name, "Cloning");
      name.dispatchEvent(new Event("input", { bubbles: true }));
      setSelect?.call(arm, "SCNT");
      arm.dispatchEvent(new Event("change", { bubbles: true }));
      form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const create = fetchMock.mock.calls.find(
      ([input, init]) => String(input).endsWith("/treatment-groups") && init?.method === "POST",
    );
    expect(JSON.parse(String(create?.[1]?.body))).toEqual({ code: "SCNT", name: "Cloning", armType: "SCNT" });
    root.unmount();
  });

  it("edits and retires reusable master records without deleting history", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/operators") && !init?.method)
        return new Response(JSON.stringify({ items: [{ id: "operator-1", name: "Tech One", active: true }] }));
      return new Response(JSON.stringify({ id: "ok" }));
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal(
      "confirm",
      vi.fn(() => true),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<MasterCatalog t={text.en} />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const row = document.querySelector(".list-row") as HTMLElement;
    await act(async () => {
      Array.from(row.querySelectorAll("button"))
        .find((button) => button.textContent === "Edit")
        ?.click();
      await Promise.resolve();
    });
    const edit = Array.from(document.querySelectorAll("form")).find((form) =>
      form.textContent?.includes("Edit Operators"),
    ) as HTMLFormElement;
    const input = edit.querySelector("input") as HTMLInputElement;
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    await act(async () => {
      setValue?.call(input, "Tech Two");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      edit.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const update = fetchMock.mock.calls.find(
      ([input, init]) => String(input).endsWith("/operators/operator-1") && init?.method === "PATCH",
    );
    expect(JSON.parse(String(update?.[1]?.body))).toEqual({ name: "Tech Two" });
    await act(async () => {
      Array.from(row.querySelectorAll("button"))
        .find((button) => button.textContent === "Inactivate")
        ?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(row.textContent).toContain("inactive");
    expect(
      fetchMock.mock.calls.filter(
        ([input, init]) => String(input).endsWith("/operators/operator-1") && init?.method === "PATCH",
      ),
    ).toHaveLength(2);
    root.unmount();
  });

  it("keeps Thai site and catalog editing controls reachable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.endsWith("/sites"))
          return new Response(JSON.stringify({ items: [{ id: "site-1", code: "KU", name: "KUVTH", active: true }] }));
        if (path.endsWith("/operators"))
          return new Response(JSON.stringify({ items: [{ id: "operator-1", name: "Tech One", active: true }] }));
        if (path.endsWith("/treatment-groups"))
          return new Response(JSON.stringify({ items: [{ id: "treatment-1", code: "SCNT", armType: "SCNT" }] }));
        return new Response(JSON.stringify({ items: [] }));
      }),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<Master t={text.th} />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await act(async () => {
      (document.querySelector(".admin-layout > section .inline-action") as HTMLButtonElement).click();
      await Promise.resolve();
    });
    expect(document.querySelectorAll(".admin-layout > section form").length).toBeGreaterThan(2);
    await act(async () => {
      Array.from(document.querySelectorAll<HTMLButtonElement>(".admin-toolbar button"))
        .find((button) => button.textContent === "แขนการทดลอง")
        ?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.querySelectorAll(".master-catalog__content select")).toHaveLength(1);
    const category = document.querySelector<HTMLSelectElement>(".master-category-select select")!;
    expect(category.options).toHaveLength(7);
    expect(category.value).toBe("treatment-groups");
    await act(async () => {
      category.value = "operators";
      category.dispatchEvent(new Event("change", { bubbles: true }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(document.querySelector('.admin-toolbar button[aria-pressed="true"]')?.textContent).toBe("ผู้ปฏิบัติงาน");
    root.unmount();
  });
});
