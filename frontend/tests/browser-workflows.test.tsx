// @vitest-environment happy-dom

import { indexedDB as fakeIndexedDB } from "fake-indexeddb";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App, { markInvalidFields } from "../src/App";
import { drainQueue, putQueue, rejectedQueueCount } from "../src/offline";
import { text } from "../src/types";
import { withoutIndexedDB } from "./helpers";

describe("browser shell workflows", () => {
  it("offers admin operator selection on imports without blocking the import workspace", async () => {
    localStorage.setItem("chronofish.language", "en");
    localStorage.setItem(
      "chronofish.auth_user",
      JSON.stringify({ id: "admin-1", email: "admin@ku.th", role: "admin" }),
    );
    sessionStorage.removeItem("chronofish.operator_id");
    window.history.replaceState(null, "", "/admin#imports");
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (input: RequestInfo | URL) =>
          new Response(
            JSON.stringify(
              String(input).endsWith("/auth/me")
                ? { user: { id: "admin-1", email: "admin@ku.th", role: "admin" } }
                : { items: [] },
            ),
          ),
      ),
    );
    const element = document.body.appendChild(document.createElement("div"));
    const root = createRoot(element);
    await act(async () => {
      root.render(<App />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(element.querySelector(".operator-menu summary")?.textContent).toContain(text.en.chooseOperator);
    expect(element.querySelector<HTMLFieldSetElement>(".page-gate")?.disabled).toBe(false);
    expect(element.querySelector('main[data-page="imports"]')).not.toBeNull();
    await act(async () => root.unmount());
  });
  it("allows master and donor batch navigation without a recording operator", async () => {
    const user = { id: "admin-1", email: "admin@ku.th", role: "admin" };
    localStorage.setItem("chronofish.language", "en");
    localStorage.setItem("chronofish.auth_user", JSON.stringify(user));
    sessionStorage.removeItem("chronofish.operator_id");
    window.history.replaceState(null, "", "/admin#master");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.endsWith("/auth/me")) return new Response(JSON.stringify({ user }));
        const items = path.includes("/donor-strains?")
          ? [{ id: "strain-1", code: "AB", active: true }]
          : path.includes("/donor-cell-lines?")
            ? [{ id: "batch-1", strainId: "strain-1", batchCode: "First batch", active: true }]
            : [];
        return new Response(JSON.stringify({ items }));
      }),
    );
    const element = document.body.appendChild(document.createElement("div"));
    const root = createRoot(element);
    const click = async (name: string) => {
      const button = Array.from(element.querySelectorAll("button")).find((item) => item.textContent === name);
      expect(button?.disabled).toBe(false);
      await act(async () => {
        button?.click();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    };
    await act(async () => root.render(<App />));
    expect(element.querySelector(".operator-gate")).not.toBeNull();
    expect(element.querySelector<HTMLFieldSetElement>(".page-gate")?.disabled).toBe(false);
    await click("Donor cells");
    await click("Manage batches");
    expect(element.textContent).toContain("First batch");
    expect(element.querySelector<HTMLButtonElement>(".master-catalog form [type=submit]")?.disabled).toBe(true);
    expect(element.querySelectorAll(".master-catalog .list-row button:disabled")).toHaveLength(2);
    await act(async () => root.unmount());
  });

  it.each(["th", "en"] as const)("keeps operator selection accessible in %s", async (language) => {
    localStorage.setItem("chronofish.language", language);
    sessionStorage.removeItem("chronofish.operator_id");
    window.location.hash = "#batches";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (input: RequestInfo | URL) =>
          new Response(
            JSON.stringify({ items: String(input).endsWith("/operators") ? [{ id: "operator-1", name: "Jan" }] : [] }),
          ),
      ),
    );
    const element = document.createElement("div");
    document.body.append(element);
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(<App />);
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      const menu = element.querySelector<HTMLDetailsElement>(".operator-menu")!;
      const summary = menu.querySelector("summary")!;
      expect(summary.textContent).toContain(text[language].chooseOperator);
      expect(menu.classList.contains("operator-menu--required")).toBe(true);
      expect(menu.open).toBe(false);
      expect(element.querySelector<HTMLFieldSetElement>(".page-gate")?.disabled).toBe(true);
      await act(async () => element.querySelector<HTMLButtonElement>(".operator-gate button")?.click());
      expect(menu.open).toBe(true);
      expect(document.activeElement?.id).toBe("operator-select");
      await act(async () =>
        document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })),
      );
      expect(menu.open).toBe(false);
      expect(document.activeElement).toBe(summary);
      menu.open = true;
      await act(async () => summary.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
      expect(menu.open).toBe(true);
      await act(async () => document.body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
      expect(menu.open).toBe(false);
      menu.open = true;
      await act(async () =>
        element.querySelector<HTMLButtonElement>(`nav button[aria-label^="${text[language].dashboard}"]`)?.click(),
      );
      expect(menu.open).toBe(false);
    } finally {
      await act(async () => root.unmount());
    }
  });
  beforeEach(withoutIndexedDB);
  afterEach(() => {
    document.body.innerHTML = "";
    localStorage.clear();
    sessionStorage.clear();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it.each(["admin", "member"] as const)(
    "keeps account actions and compact navigation accessible for %s",
    async (role) => {
      const user = { id: "account-1", email: "researcher@ku.th", role, operatorId: "operator-1" };
      localStorage.setItem("chronofish.auth_user", JSON.stringify(user));
      localStorage.setItem("chronofish.language", "en");
      window.history.replaceState(null, "", role === "member" ? "/#members" : "/#export");
      const fetch = vi.fn(
        async (url: string) =>
          new Response(
            JSON.stringify(
              url.endsWith("/auth/me")
                ? { user }
                : {
                    items: url.endsWith("/operators")
                      ? [{ id: user.operatorId, name: user.operatorId === "operator-1" ? "Jan" : "New researcher" }]
                      : [],
                  },
            ),
            {
              headers: { "Content-Type": "application/json" },
            },
          ),
      );
      vi.stubGlobal("fetch", fetch);
      const element = document.createElement("div");
      document.body.append(element);
      const root = createRoot(element);
      try {
        await act(async () => {
          root.render(<App />);
          await new Promise((resolve) => setTimeout(resolve, 0));
        });
        expect(element.querySelector(".account-menu > summary")?.getAttribute("aria-label")).toBe(
          "Account and profile",
        );
        expect(element.querySelector(".account-menu .account-badge")?.textContent).toContain(user.email);
        expect(element.querySelectorAll(".nav-label--compact")).toHaveLength(4);
        if (role === "member")
          expect(element.querySelector('[aria-current="page"] .nav-label')?.textContent).toBe(text.en.dashboard);
        for (const label of element.querySelectorAll(".nav-label--compact")) {
          expect(label.closest("button")?.getAttribute("aria-label")).toContain(label.textContent);
        }
        expect(element.querySelector('a[href="/admin"]') !== null).toBe(role === "admin");
        expect(element.querySelector("#operator-select")).toBeNull();
        expect(element.querySelector(".account-menu__panel")?.textContent).toContain("My profile");
        await act(async () => element.querySelector<HTMLButtonElement>(".language")?.click());
        expect(element.querySelector(".account-menu > summary")?.getAttribute("aria-label")).toBe("บัญชีและโปรไฟล์");
        expect(element.querySelector(".nav-label--compact")?.textContent).toBe("สรุปผล");
        await act(async () => {
          Array.from(element.querySelectorAll<HTMLButtonElement>(".account-menu button"))
            .find((button) => button.textContent === "โปรไฟล์ของฉัน")
            ?.click();
          await new Promise((resolve) => setTimeout(resolve, 0));
        });
        expect(location.hash).toBe("#profile");
        expect(element.querySelector(".profile-page h1")?.textContent).toBe("โปรไฟล์ของฉัน");
        expect(element.querySelector<HTMLFieldSetElement>(".page-gate")?.disabled).toBe(false);
        expect(element.querySelector("#operator-select")).toBeNull();
        await act(async () => {
          window.location.hash = "#dashboard";
          window.dispatchEvent(new HashChangeEvent("hashchange"));
          await new Promise((resolve) => setTimeout(resolve, 0));
        });
        expect(element.querySelector(".profile-page")).toBeNull();
        await act(async () => {
          window.location.hash = "#profile";
          window.dispatchEvent(new HashChangeEvent("hashchange"));
          await new Promise((resolve) => setTimeout(resolve, 0));
        });
        expect(element.querySelector(".profile-page")).not.toBeNull();
        if (role === "member") {
          user.operatorId = "operator-2";
          await act(async () => {
            window.dispatchEvent(new Event("chronofish:auth-refresh"));
            await new Promise((resolve) => setTimeout(resolve, 0));
          });
          expect(element.querySelector(".profile-page dl")?.textContent).toContain("New researcher");
          expect(element.querySelector(".account-menu > summary")?.textContent).toContain("New researcher");
        }
        await act(async () => element.querySelector<HTMLButtonElement>(".logout-button")?.click());
        expect(fetch).toHaveBeenCalledWith("/api/v1/auth/logout", expect.objectContaining({ method: "POST" }));
        expect(localStorage.getItem("chronofish.auth_user")).toBeNull();
        expect(element.querySelector("#login-email")).not.toBeNull();
      } finally {
        await act(async () => root.unmount());
      }
    },
  );

  it("keeps the lab navigation keyboard reachable and switches language", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () => new Response(JSON.stringify({ items: [] }), { headers: { "Content-Type": "application/json" } }),
      ),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await Promise.resolve();
    });
    expect(document.body.textContent).toContain("KUVACB AqLIMS");
    const navigation = document.querySelector('nav[aria-label="เมนูหลัก"]')!;
    expect(navigation).not.toBeNull();
    expect(navigation.querySelector(".nav-disclosure summary")?.textContent).toContain("งานต่อเนื่องและรายงาน");
    expect(Array.from(navigation.querySelectorAll("button")).every((button) => button.tabIndex >= 0)).toBe(true);
    expect(document.querySelectorAll('[role="tab"][tabindex="0"]')).toHaveLength(1);
    const language = document.querySelector<HTMLButtonElement>('[aria-label="เปลี่ยนภาษาเป็นอังกฤษ"]');
    expect(language?.textContent).toBe("EN");
    await act(async () => {
      language?.click();
      await Promise.resolve();
    });
    expect(document.querySelector("nav")?.textContent).toContain("Experiment dashboard");
    expect(document.querySelector("nav")?.textContent).toContain("Developmental tracking");
    expect(document.querySelector("nav")?.textContent).toContain("New experiment");
    expect(document.querySelector("nav")?.textContent).toContain("Longitudinal tracking");
    root.unmount();
  });

  it.each([
    ["admin", "/#audit", true],
    ["admin", "/admin?auditRecordId=batch-1#audit", true],
    ["member", "/#audit", false],
  ] as const)("keeps audit navigation authorized for %s at %s", async (role, url, allowed) => {
    const user = { id: "account-1", email: "researcher@ku.th", role, operatorId: "operator-1" };
    localStorage.setItem("chronofish.auth_user", JSON.stringify(user));
    localStorage.setItem("chronofish.language", "en");
    window.history.replaceState(null, "", url);
    const fetch = vi.fn(
      async (input: RequestInfo | URL) =>
        new Response(JSON.stringify(String(input).endsWith("/auth/me") ? { user } : { items: [] })),
    );
    vi.stubGlobal("fetch", fetch);
    const element = document.createElement("div");
    document.body.append(element);
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(<App />);
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      const system = Array.from(element.querySelectorAll("nav details")).find((group) =>
        group.querySelector("summary")?.textContent?.includes("Reference & system"),
      );
      expect(Boolean(system)).toBe(allowed);
      expect(system?.textContent?.includes(text.en.audit) ?? false).toBe(allowed);
      expect(fetch.mock.calls.some(([input]) => String(input).includes("/audit-log"))).toBe(allowed);
      if (allowed) {
        expect(element.querySelector('nav button[aria-current="page"]')?.textContent).toContain(text.en.audit);
        await act(async () => {
          window.location.hash = url.startsWith("/admin") ? "#admin" : "#my-requests";
          window.dispatchEvent(new PopStateEvent("popstate"));
          await Promise.resolve();
          window.location.hash = "#audit";
          window.dispatchEvent(new PopStateEvent("popstate"));
          await Promise.resolve();
        });
        expect(document.title).toContain(text.en.audit);
      } else expect(document.title).toContain(text.en.dashboard);
    } finally {
      await act(async () => root.unmount());
    }
  });

  it("opens a separate administrator workspace with its own navigation", async () => {
    window.history.replaceState(null, "", "/admin#admin");
    localStorage.setItem("chronofish.language", "en");
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () => new Response(JSON.stringify({ items: [] }), { headers: { "Content-Type": "application/json" } }),
      ),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await Promise.resolve();
    });
    expect(document.querySelector("nav")?.textContent).toContain("Administration");
    expect(document.querySelector("nav")?.textContent).toContain("Corrections");
    expect(document.querySelector("nav")?.textContent).not.toContain("New experiment");
    await act(async () => {
      window.history.pushState(null, "", "/admin#corrections");
      window.dispatchEvent(new PopStateEvent("popstate"));
      await Promise.resolve();
    });
    expect(document.title).toBe("Corrections · KUVACB Admin");
    expect(document.querySelector<HTMLAnchorElement>('a[href="/"]')).not.toBeNull();
    root.unmount();
  });

  it("announces route changes and restores focus for history navigation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () => new Response(JSON.stringify({ items: [] }), { headers: { "Content-Type": "application/json" } }),
      ),
    );
    vi.stubGlobal("scrollTo", vi.fn());
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await Promise.resolve();
    });

    const batches = Array.from(document.querySelectorAll<HTMLButtonElement>("nav button")).find(
      (button) => button.querySelector(".nav-label")?.textContent === "การทดลองใหม่",
    );
    await act(async () => {
      batches?.click();
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    expect(document.title).toBe("การทดลองใหม่ · KUVACB AqLIMS");
    expect(document.activeElement?.id).toBe("main-content");

    await act(async () => {
      window.history.pushState(null, "", `${window.location.pathname}#my-requests`);
      window.dispatchEvent(new PopStateEvent("popstate"));
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    expect(document.title).toBe("คำร้องของฉัน · KUVACB AqLIMS");
    expect(document.activeElement?.id).toBe("main-content");
    const current = document.querySelector<HTMLButtonElement>('[aria-current="page"]')!;
    const pushState = vi.spyOn(window.history, "pushState");
    await act(async () => {
      current.click();
      await Promise.resolve();
    });
    expect(pushState).not.toHaveBeenCalled();
    await act(async () => {
      window.history.replaceState(null, "", `${window.location.pathname}#not-a-page`);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
      await Promise.resolve();
    });
    expect(document.querySelector('[aria-current="page"]')?.textContent).toBe(current.textContent);
    root.unmount();
  });

  it("keeps a dropdown selection between its native input and change events", async () => {
    sessionStorage.setItem("chronofish.operator_id", "operator-1");
    window.location.hash = "#batches";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.endsWith("/operators"))
          return new Response(JSON.stringify({ items: [{ id: "operator-1", name: "Tech" }] }));
        if (path.endsWith("/sites"))
          return new Response(JSON.stringify({ items: [{ id: "site-1", code: "LAB", name: "Lab" }] }));
        if (path.endsWith("/protocols"))
          return new Response(JSON.stringify({ items: [{ id: "protocol-1", name: "SCNT" }] }));
        if (path.endsWith("/treatment-groups"))
          return new Response(JSON.stringify({ items: [{ id: "group-1", code: "SCNT" }] }));
        return new Response(JSON.stringify({ items: [] }));
      }),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await act(async () => {
      document.querySelector<HTMLButtonElement>(".page-heading .button--primary")?.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await vi.waitFor(() => expect(document.querySelector('option[value="site-1"]')).not.toBeNull());
    expect(document.querySelector(".operator-menu > summary")?.textContent).toContain("Tech");
    expect(document.querySelector(".form-actions .recording-operator")?.textContent).toContain("Tech");
    const site = document.querySelector<HTMLSelectElement>('select:has(option[value="site-1"])')!;

    await act(async () => {
      site.value = "site-1";
      site.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    });
    await act(async () => {
      site.dispatchEvent(new Event("change", { bubbles: true }));
      await Promise.resolve();
    });

    expect(site.value).toBe("site-1");
    root.unmount();
  });

  it("marks invalid required fields and links them to the error summary", () => {
    const form = document.createElement("form");
    form.innerHTML = "<label>รหัสสถานที่<input required></label><label>ชื่อสถานที่<input required></label>";
    document.body.append(form);
    const invalid = form.querySelector<HTMLInputElement>("input[required]");
    expect(markInvalidFields(form, "master", "th")).toHaveLength(2);
    expect(invalid?.getAttribute("aria-invalid")).toBe("true");
    expect(invalid?.getAttribute("aria-describedby")).toContain(`${invalid?.id}-error`);
    expect(invalid?.parentElement?.getAttribute("data-field-error")).toBe("กรุณากรอกหรือแก้ไขข้อมูลในช่องนี้");
    const secondForm = form.cloneNode(true) as HTMLFormElement;
    secondForm.querySelectorAll("input").forEach((input) => {
      input.removeAttribute("id");
      input.removeAttribute("aria-invalid");
      input.removeAttribute("aria-describedby");
    });
    document.body.append(secondForm);
    const secondErrors = markInvalidFields(secondForm, "master", "th");
    expect(secondErrors[0]?.id).not.toBe(invalid?.id);
  });

  it("uses only label text for a required select in the validation summary", () => {
    const form = document.createElement("form");
    form.innerHTML =
      '<label>Site<select required><option value="">Choose site</option><option value="a">Lab A</option></select></label>';
    document.body.append(form);
    const errors = markInvalidFields(form, "batches", "en");
    expect(errors[0].label).toBe("Site");
    expect(document.getElementById(errors[0].id)).toBe(form.querySelector("select"));
  });

  it("keeps existing accessibility references and gives English fallback labels to invalid fields", () => {
    const reservedId = document.createElement("span");
    reservedId.id = "invalid-fish-2";
    document.body.append(reservedId);
    const form = document.createElement("form");
    form.innerHTML = [
      '<input id="existing-code" required aria-label="Fish code" aria-describedby="format-hint">',
      '<textarea required aria-label="Observation notes"></textarea>',
      '<select required><option value="">Choose</option></select>',
      '<input required value="already valid">',
    ].join("");
    document.body.append(form);

    const errors = markInvalidFields(form, "fish", "en");
    const existing = form.querySelector<HTMLInputElement>("#existing-code")!;
    const generated = form.querySelector<HTMLSelectElement>("select")!;
    expect(errors.map((error) => error.label)).toEqual(["Fish code", "Observation notes", "Field 3"]);
    expect(existing.getAttribute("aria-describedby")).toBe("format-hint existing-code-error");
    expect(generated.id).toBe("invalid-fish-4");
    expect(errors.every((error) => error.message === "Enter or correct this field.")).toBe(true);
    expect(form.querySelector('input[value="already valid"]')?.hasAttribute("aria-invalid")).toBe(false);
  });

  it("keeps every workflow route and its Thai and English navigation label in sync", async () => {
    sessionStorage.setItem("chronofish.operator_id", "operator-1");
    localStorage.setItem("chronofish.language", "en");
    window.location.hash = "#controls";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () => new Response(JSON.stringify({ items: [] }), { headers: { "Content-Type": "application/json" } }),
      ),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const pages = ["dashboard", "due", "batches", "fish", "promotions", "export"] as const;
    expect(document.querySelector('[aria-current="page"]')?.textContent).toContain(text.en.dashboard);
    expect(document.querySelector('a[href="#controls"]')).toBeNull();
    const navigate = async (page: (typeof pages)[number]) => {
      await act(async () => {
        window.history.pushState(null, "", `/#${page}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      return Array.from(document.querySelectorAll('[aria-current="page"]'));
    };
    for (const page of pages) {
      const current = await navigate(page);
      expect(current.some((item) => item.textContent?.includes(text.en[page]))).toBe(true);
    }

    await act(async () => {
      document.querySelector<HTMLButtonElement>(".language")?.click();
      await Promise.resolve();
    });
    for (const page of pages) {
      const current = await navigate(page);
      expect(current.some((item) => item.textContent?.includes(text.th[page]))).toBe(true);
    }
    root.unmount();
  });

  it("renders populated Thai work queues across the connected laboratory workflows", async () => {
    sessionStorage.setItem("chronofish.operator_id", "operator-1");
    window.history.replaceState(null, "", "/#dashboard");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.includes("/analytics/dashboard"))
          return new Response(
            JSON.stringify({
              reportMeta: { generatedAt: "2026-09-02T01:00:00Z", timingProfileVersions: [1] },
              kpi: { stage1: { nActivated: 2, nPromoted: 1, controlComparison: [] }, stage2: { nAlive: 1 } },
              funnel: { items: [{ step: "Activated", count: 2 }] },
              survival: { items: [] },
              timingDeviation: { items: [] },
              abnormalityOnset: { items: [] },
              fishSurvival: { items: [] },
              observationGaps: { items: [] },
              pipeline: { items: [] },
            }),
          );
        if (path.includes("/fish/roll-call"))
          return new Response(JSON.stringify({ items: [{ fishId: "fish-1", fishCode: "F-1", condition: "NORMAL" }] }));
        if (path.includes("/promotions/pending"))
          return new Response(
            JSON.stringify({ items: [{ embryoId: "embryo-1", embryoCode: "B-1_1_1", condition: "ABNORMAL" }] }),
          );
        if (path.includes("/timing-profiles/current"))
          return new Response(
            JSON.stringify({
              id: "profile-1",
              version: 1,
              entries: [{ stageCode: "stage_01_1C", stageLabel: "Activated", expectedHpa: 2.5 }],
            }),
          );
        if (path.includes("/timing-profiles?")) return new Response(JSON.stringify({ items: [] }));
        if (path.includes("/control-arm-counts"))
          return new Response(
            JSON.stringify({ items: [{ armType: "IVF", stageCode: "stage_01_1C", nNormal: 1, nAbnormal: 0 }] }),
          );
        if (path.includes("/protocols/") && path.includes("/stages"))
          return new Response(JSON.stringify({ items: [{ code: "stage_01_1C", label: "Activated" }] }));
        if (path.endsWith("/batches"))
          return new Response(
            JSON.stringify({
              items: [{ id: "batch-1", batchCode: "B-1", experimentDate: "2026-09-01", protocolId: "protocol-1" }],
            }),
          );
        if (path.endsWith("/fish"))
          return new Response(
            JSON.stringify({ items: [{ id: "fish-1", fishCode: "F-1", status: "ALIVE", condition: "NORMAL" }] }),
          );
        if (path.endsWith("/sites"))
          return new Response(JSON.stringify({ items: [{ id: "site-1", code: "KU", name: "KUVTH" }] }));
        if (path.endsWith("/operators") || path.includes("/operators?"))
          return new Response(JSON.stringify({ items: [{ id: "operator-1", name: "Tech One" }] }));
        if (path.endsWith("/protocols"))
          return new Response(JSON.stringify({ items: [{ id: "protocol-1", name: "SCNT" }] }));
        if (path.endsWith("/fish-boxes"))
          return new Response(JSON.stringify({ items: [{ id: "box-1", boxCode: "A-01" }] }));
        return new Response(JSON.stringify({ items: [] }));
      }),
    );
    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    for (const page of ["batches", "fish", "promotions", "export"] as const) {
      await act(async () => {
        window.history.pushState(null, "", `/#${page}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(
        Array.from(document.querySelectorAll('[aria-current="page"]')).some((item) =>
          item.textContent?.includes(text.th[page]),
        ),
      ).toBe(true);
    }
    expect(document.body.textContent).toContain("B-1");
    root.unmount();
  });

  it("keeps rejected writes visible until the user reviews or discards them", async () => {
    vi.stubGlobal("indexedDB", fakeIndexedDB);
    Object.defineProperty(navigator, "onLine", { configurable: true, value: false });
    localStorage.setItem("chronofish.operator_id", "operator-a");
    localStorage.setItem("chronofish.device_id", "device-a");
    await putQueue("/batches", { batchCode: "REJECTED" });

    Object.defineProperty(navigator, "onLine", { configurable: true, value: true });
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ error: { message: "invalid business state" } }), {
            status: 422,
            headers: { "Content-Type": "application/json" },
          }),
      ),
    );
    await drainQueue(true);
    expect(await rejectedQueueCount()).toBe(1);

    const rootElement = document.createElement("div");
    document.body.append(rootElement);
    const root = createRoot(rootElement);
    await act(async () => {
      root.render(<App />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const language = document.querySelector<HTMLButtonElement>('[aria-label="เปลี่ยนภาษาเป็นอังกฤษ"]');
    await act(async () => {
      language?.click();
      await Promise.resolve();
    });

    await vi.waitFor(() => expect(document.querySelector(".queue")?.textContent).toBe("Pending 1"));
    expect(document.querySelector(".queue")?.getAttribute("data-state")).toBe("pending");
    expect(document.body.textContent).toContain("invalid business state");
    const review = Array.from(document.querySelectorAll("button")).find(
      (button) => button.textContent === "Open related page",
    );
    await act(async () => {
      review?.click();
      await Promise.resolve();
    });
    expect(document.querySelector('[aria-current="page"] .nav-label')?.textContent).toBe("New experiment");
    vi.stubGlobal(
      "confirm",
      vi.fn(() => true),
    );
    const discard = Array.from(document.querySelectorAll("button")).find(
      (button) => button.textContent === "Discard rejected change",
    );
    await act(async () => {
      discard?.click();
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(document.querySelector(".queue")?.textContent).toBe("Saved"));
    expect(document.querySelector(".queue")?.getAttribute("data-state")).toBe("saved");
    expect(await rejectedQueueCount()).toBe(0);
    root.unmount();
  });
});
