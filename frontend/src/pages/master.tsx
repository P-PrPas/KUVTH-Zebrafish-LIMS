import { type FormEvent, useCallback, useEffect, useState } from "react";
import { type ApiItem, get } from "../api/client";
import { Empty, ErrorMessage, RecordingOperator } from "../components";
import { putQueue, type QueuedWrite } from "../offline";
import { type AppText, text } from "../types";

type MasterResource =
  | "operators"
  | "donor-strains"
  | "donor-cell-lines"
  | "recipient-egg-breeds"
  | "egg-holding-media"
  | "recipient-egg-lots"
  | "csof-lots"
  | "experiment-groups"
  | "treatment-groups"
  | "fish-boxes";
const masterConfig: Record<
  MasterResource,
  {
    label: string;
    fields: {
      key: string;
      label: string;
      type?: string;
      options?: string[];
      required?: boolean;
      placeholder?: string;
    }[];
  }
> = {
  "experiment-groups": {
    label: "Experiment groups",
    fields: [
      { key: "code", label: "Code", required: true },
      { key: "name", label: "Name", required: true },
      { key: "description", label: "Description" },
    ],
  },
  operators: { label: "Operators", fields: [{ key: "name", label: "Name", required: true }] },
  "donor-strains": {
    label: "Donor strain",
    fields: [{ key: "code", label: "Strain", required: true }],
  },
  "donor-cell-lines": {
    label: "Donor batch",
    fields: [
      { key: "preparation", label: "Types of Specimen", options: ["DISSOCIATED", "CHUNKS", "UNKNOWN"], required: true },
      { key: "preservation", label: "Preservation", options: ["FRESH", "CRYOPRESERVED", "UNKNOWN"], required: true },
      { key: "batchCode", label: "Batch code" },
      { key: "sampleInfo", label: "Cryovial / sample detail" },
    ],
  },
  "recipient-egg-breeds": {
    label: "Recipient egg breeds",
    fields: [{ key: "code", label: "Breed", required: true }],
  },
  "egg-holding-media": {
    label: "Egg holding medium",
    fields: [{ key: "code", label: "Medium name", required: true }],
  },
  "recipient-egg-lots": {
    label: "Recipient egg lots",
    fields: [
      { key: "breedId", label: "Breed", required: true },
      { key: "lotDate", label: "Egg stripping date", type: "date" },
      { key: "donorFishCode", label: "Donor fish code" },
      { key: "label", label: "Label", required: true, placeholder: "[E1...] YYYY-MM-DD" },
    ],
  },
  "csof-lots": {
    label: "Medium lots",
    fields: [
      { key: "mediumId", label: "Medium name", required: true },
      { key: "lotCode", label: "Lot code", required: true, placeholder: "[medium name] YYYY-NN" },
    ],
  },
  "treatment-groups": {
    label: "Treatment groups",
    fields: [
      { key: "code", label: "Code", required: true },
      { key: "name", label: "Name" },
      { key: "armType", label: "Arm type", options: ["SCNT"], required: true },
    ],
  },
  "fish-boxes": {
    label: "Fish boxes",
    fields: [
      { key: "boxCode", label: "Box code", required: true },
      { key: "siteId", label: "Site ID" },
    ],
  },
};
const thaiResource: Record<MasterResource, string> = {
  "experiment-groups": "โครงการวิจัย",
  operators: "ผู้ปฏิบัติงาน",
  "donor-strains": "เซลล์ผู้ให้",
  "donor-cell-lines": "ชุดเซลล์ผู้ให้",
  "recipient-egg-lots": "ชุดไข่ผู้รับ",
  "recipient-egg-breeds": "สายพันธุ์ไข่ผู้รับ",
  "egg-holding-media": "อาหารเลี้ยงไข่ (Egg holding medium)",
  "csof-lots": "ชุดอาหารเลี้ยงไข่",
  "treatment-groups": "แขนการทดลอง",
  "fish-boxes": "ตู้ปลา",
};
const thaiField: Record<string, string> = {
  description: "คำอธิบาย",
  name: "ชื่อ",
  strain: "สายพันธุ์",
  preparation: "รูปแบบตัวอย่าง (Types of Specimen)",
  preservation: "การเก็บรักษา",
  batchCode: "รหัสชุด",
  sampleInfo: "รายละเอียดตัวอย่าง/หลอดแช่แข็ง",
  breedId: "สายพันธุ์",
  mediumId: "ชื่ออาหารเลี้ยงไข่",
  lotDate: "วันที่รีดไข่",
  donorFishCode: "รหัสปลาผู้ให้ไข่",
  label: "ชื่อเรียก",
  lotCode: "รหัสชุด",
  code: "รหัส",
  armType: "ประเภทแขนการทดลอง",
  boxCode: "รหัสตู้ปลา",
  siteId: "สถานที่",
};

export function Master({ t, writable = true }: { t: AppText; writable?: boolean }) {
  const thai = t === text.th;
  const [sites, setSites] = useState<ApiItem[]>([]);
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [timeZone, setTimeZone] = useState("");
  const [editing, setEditing] = useState<ApiItem | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const load = useCallback(() => {
    setLoading(true);
    setError("");
    setLoadFailed(false);
    void get("/sites")
      .then((data) => setSites(data.items ?? []))
      .catch((e: Error) => {
        setError(e.message);
        setLoadFailed(true);
      })
      .finally(() => setLoading(false));
  }, []);
  useEffect(load, [load]);
  useEffect(() => {
    if (!loadFailed) return;
    window.addEventListener("online", load);
    return () => window.removeEventListener("online", load);
  }, [load, loadFailed]);
  useEffect(() => {
    const refresh = (event: Event) => {
      const { path } = (event as CustomEvent<QueuedWrite>).detail;
      if (path !== "/sites" && !path.startsWith("/sites/")) return;
      setMessage("");
      load();
    };
    const reject = (event: Event) => {
      const detail = (event as CustomEvent<QueuedWrite>).detail;
      if (detail.path === "/sites" || detail.path.startsWith("/sites/")) {
        load();
        setMessage("");
        setError(detail.lastError ?? "Queued site rejected");
      }
    };
    window.addEventListener("chronofish:queue-drained", refresh);
    window.addEventListener("chronofish:queue-rejected", reject);
    return () => {
      window.removeEventListener("chronofish:queue-drained", refresh);
      window.removeEventListener("chronofish:queue-rejected", reject);
    };
  }, [load]);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!writable) return;
    const draft = { code, name, timeZone };
    setMessage("");
    setError("");
    try {
      const result = await putQueue("/sites", draft);
      setCode("");
      setName("");
      setTimeZone("");
      if (result.queued) {
        setSites((current) => [{ ...draft, id: `queued-${Date.now()}`, queued: true }, ...current]);
        setMessage(thai ? "บันทึกไว้แล้ว ระบบจะซิงก์อัตโนมัติ" : "Saved locally; will sync automatically");
      } else {
        setMessage(thai ? "บันทึกแล้ว" : "Saved");
        load();
      }
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const editSite = async (event: FormEvent) => {
    event.preventDefault();
    if (!writable || !editing) return;
    const previous = sites;
    setMessage("");
    setError("");
    setSites((current) =>
      current.map((item) =>
        item.id === editing.id
          ? { ...item, code: editing.code, name: editing.name, timeZone: editing.timeZone, queued: true }
          : item,
      ),
    );
    try {
      await putQueue(
        `/sites/${editing.id}`,
        { code: editing.code, name: editing.name, timeZone: editing.timeZone, active: editing.active !== false },
        "application/json",
        "PATCH",
      );
      setEditing(null);
      setMessage(thai ? "แก้ไขสถานที่แล้ว" : "Site updated");
    } catch (e) {
      setSites(previous);
      setError((e as Error).message);
    }
  };
  const inactivate = async (site: ApiItem) => {
    if (!writable) return;
    if (!window.confirm(thai ? `เลิกใช้ ${String(site.code)} หรือไม่?` : `Inactivate ${String(site.code)}?`)) return;
    const previous = sites;
    setMessage("");
    setError("");
    setSites((current) =>
      current.map((item) => (item.id === site.id ? { ...item, active: false, queued: true } : item)),
    );
    try {
      await putQueue(`/sites/${site.id}`, { active: false }, "application/json", "PATCH");
      setMessage(thai ? "เลิกใช้สถานที่แล้ว" : "Site inactivated");
    } catch (e) {
      setSites(previous);
      setError((e as Error).message);
    }
  };
  return (
    <section className="work-screen master-workspace">
      <div className="page-heading">
        <div>
          <p className="eyebrow">{thai ? "ข้อมูลอ้างอิงของห้องแล็บ" : "LAB REFERENCE DATA"}</p>
          <h1>{t.master}</h1>
          <p className="muted">
            {thai
              ? "จัดการรายชื่อ สถานที่ วัสดุ และกลุ่มที่ใช้ซ้ำในการบันทึกการทดลอง"
              : "Manage the people, locations, materials and groups reused across experiment records."}
          </p>
        </div>
      </div>
      <div className="admin-layout">
        <section className="task-surface">
          <div className="task-section__head">
            <div>
              <h2>{thai ? "สถานที่ปฏิบัติงาน" : "Lab locations"}</h2>
              <p className="muted">
                {thai
                  ? "ใช้ระบุสถานที่ของการทดลองและตู้ปลา"
                  : "Used to identify where experiments and fish boxes are located."}
              </p>
            </div>
          </div>
          <details className="management-create">
            <summary>{thai ? "เพิ่มสถานที่ปฏิบัติงาน" : "Add lab location"}</summary>
            <form className="form-card form-card--inline" onSubmit={submit}>
              <label>
                {thai ? "รหัสสถานที่" : "Site code"}
                <input required value={code} onChange={(e) => setCode(e.target.value)} />
              </label>
              <label>
                {thai ? "ชื่อสถานที่" : "Site name"}
                <input required value={name} onChange={(e) => setName(e.target.value)} />
              </label>
              <label>
                {thai ? "เขตเวลา (IANA)" : "Time zone (IANA)"}
                <input
                  required
                  list="site-time-zones"
                  value={timeZone}
                  onChange={(e) => setTimeZone(e.target.value)}
                  placeholder="Asia/Bangkok"
                />
              </label>
              <datalist id="site-time-zones">
                <option value="Asia/Bangkok" />
                <option value="America/Detroit" />
              </datalist>
              <RecordingOperator />
              <button className="button button--primary" type="submit" disabled={!writable}>
                {t.save}
              </button>
            </form>
          </details>
          {editing && (
            <form className="form-card form-card--inline" onSubmit={editSite}>
              <label>
                {thai ? "แก้ไขรหัส" : "Editing code"}
                <input
                  required
                  value={String(editing.code ?? "")}
                  onChange={(e) => setEditing({ ...editing, code: e.target.value })}
                />
              </label>
              <label>
                {thai ? "แก้ไขชื่อ" : "Editing name"}
                <input
                  required
                  value={String(editing.name ?? "")}
                  onChange={(e) => setEditing({ ...editing, name: e.target.value })}
                />
              </label>
              <label>
                {thai ? "เขตเวลา (IANA)" : "Time zone (IANA)"}
                <input
                  required
                  list="site-time-zones"
                  value={String(editing.timeZone ?? "")}
                  onChange={(e) => setEditing({ ...editing, timeZone: e.target.value })}
                />
              </label>
              <RecordingOperator />
              <button className="button button--primary" disabled={!writable}>
                {thai ? "บันทึกการแก้ไข" : "Save changes"}
              </button>
              <button className="button button--secondary" type="button" onClick={() => setEditing(null)}>
                {thai ? "ยกเลิก" : "Cancel"}
              </button>
            </form>
          )}
          {message && (
            <p className="notice" role="status">
              {message}
            </p>
          )}
          {error && <ErrorMessage message={error} toast />}
          {loading ? (
            <p className="notice" role="status">
              {thai ? "กำลังโหลดสถานที่…" : "Loading sites…"}
            </p>
          ) : loadFailed ? (
            <button className="button button--secondary" type="button" onClick={load}>
              {thai ? "\u0e25\u0e2d\u0e07\u0e2d\u0e35\u0e01\u0e04\u0e23\u0e31\u0e49\u0e07" : "Retry"}
            </button>
          ) : sites.length === 0 ? (
            <Empty message={t.empty} />
          ) : (
            <div className="list">
              {sites.map((site) => (
                <div className="list-row" key={String(site.id)}>
                  <span>
                    <strong>{String(site.code)}</strong>
                    <small>{String(site.name)}</small>
                    <small>{String(site.timeZone ?? (thai ? "ยังไม่กำหนดเขตเวลา" : "Time zone missing"))}</small>
                  </span>
                  <span>
                    <span className="pill">
                      {site.active === false ? (thai ? "เลิกใช้แล้ว" : "inactive") : thai ? "กำลังใช้งาน" : "active"}
                    </span>
                    <button
                      className="inline-action"
                      type="button"
                      disabled={!writable}
                      onClick={() => setEditing(site)}
                    >
                      {thai ? "แก้ไข" : "Edit"}
                    </button>
                    {site.active !== false && (
                      <button
                        className="inline-action inline-action--danger"
                        type="button"
                        disabled={!writable}
                        onClick={() => void inactivate(site)}
                      >
                        {thai ? "เลิกใช้" : "Inactivate"}
                      </button>
                    )}
                  </span>
                </div>
              ))}
            </div>
          )}
        </section>
        <MasterCatalog t={t} writable={writable} />
      </div>
    </section>
  );
}

const lotResources: Partial<Record<MasterResource, MasterResource>> = {
  "recipient-egg-breeds": "recipient-egg-lots",
  "egg-holding-media": "csof-lots",
};
const categories = (Object.keys(masterConfig) as MasterResource[]).filter(
  (key) => key !== "donor-cell-lines" && !Object.values(lotResources).includes(key),
);
const isLotLink = (key: string) => key === "breedId" || key === "mediumId";

export function MasterCatalog({ t = text.en, writable = true }: { t?: AppText; writable?: boolean } = {}) {
  const thai = t === text.th;
  const [resource, setResource] = useState<MasterResource>("operators");
  const [strain, setStrain] = useState<ApiItem | null>(null);
  const [showLots, setShowLots] = useState(false);
  const lotResource = lotResources[resource];
  const current = strain ? "donor-cell-lines" : showLots && lotResource ? lotResource : resource;
  const selectResource = (next: MasterResource) => {
    setShowLots(false);
    setStrain(null);
    setResource(next);
  };
  return (
    <section className="master-catalog task-surface">
      <div>
        <p className="eyebrow">{thai ? "รายการที่ใช้ซ้ำ" : "REUSABLE REFERENCE LISTS"}</p>
        <h2>{thai ? "บุคลากร วัสดุ และโครงการวิจัย" : "People, materials and experiment groups"}</h2>
        <p className="task-intro">
          {thai
            ? "เลือกประเภทข้อมูลหนึ่งรายการเพื่อเพิ่ม แก้ไข หรือเลิกใช้ โดยประวัติเดิมจะไม่ถูกลบ"
            : "Choose one data type to add, edit or retire without deleting historical records."}
        </p>
      </div>
      <div className="master-catalog__layout">
        <label className="master-category-select">
          {thai ? "ประเภทข้อมูล" : "Data type"}
          <select value={resource} onChange={(event) => selectResource(event.target.value as MasterResource)}>
            {categories.map((key) => (
              <option key={key} value={key}>
                {thai ? thaiResource[key] : key === "donor-strains" ? "Donor cells" : masterConfig[key].label}
              </option>
            ))}
          </select>
        </label>
        <nav className="admin-toolbar" aria-label={thai ? "ประเภทข้อมูล" : "Data type"}>
          {categories.map((key) => (
            <button
              type="button"
              key={key}
              aria-pressed={resource === key}
              className={resource === key ? "tab tab--active" : "tab"}
              onClick={() => selectResource(key)}
            >
              {thai ? thaiResource[key] : key === "donor-strains" ? "Donor cells" : masterConfig[key].label}
            </button>
          ))}
        </nav>
        <div className="master-catalog__content">
          {lotResource && (
            <div className="task-section__head">
              <h3>{thai ? thaiResource[current] : masterConfig[current].label}</h3>
              <button className="button button--secondary" type="button" onClick={() => setShowLots(!showLots)}>
                {showLots ? (thai ? "กลับไปยังประเภท" : "Back to classes") : thai ? "จัดการล็อต" : "Manage lots"}
              </button>
            </div>
          )}
          {strain && (
            <div className="task-section__head">
              <h3>
                {thai ? "ชุดเซลล์ผู้ให้" : "Donor batches"} · {String(strain.code)}
              </h3>
              <button className="button button--secondary" type="button" onClick={() => setStrain(null)}>
                {thai ? "กลับไปยังสายพันธุ์" : "Back to strains"}
              </button>
            </div>
          )}
          <MasterRecords
            key={strain ? String(strain.id) : current}
            resource={current}
            lotParent={showLots ? resource : undefined}
            strain={strain}
            onSelectStrain={setStrain}
            t={t}
            writable={writable}
          />
        </div>
      </div>
    </section>
  );
}

function supportsReactivation(resource: MasterResource) {
  return (
    resource === "donor-strains" ||
    resource === "donor-cell-lines" ||
    !!lotResources[resource] ||
    Object.values(lotResources).includes(resource)
  );
}

async function listMasterRecords(resource: MasterResource, strain: ApiItem | null): Promise<ApiItem[]> {
  if (!supportsReactivation(resource)) {
    return (await get(`/${resource}`)).items ?? [];
  }
  const query = new URLSearchParams({ limit: "500", includeInactive: "true" });
  const items: ApiItem[] = [];
  let cursor: string | undefined;
  do {
    if (cursor) query.set("cursor", cursor);
    const data = await get(`/${resource}?${query}`);
    items.push(...(data.items ?? []));
    cursor = data.nextCursor ? String(data.nextCursor) : undefined;
  } while (cursor);
  return strain ? items.filter((item) => item.strainId === strain.id) : items;
}

function MasterRecords({
  resource,
  lotParent,
  strain,
  onSelectStrain,
  t,
  writable,
}: {
  resource: MasterResource;
  lotParent?: MasterResource;
  strain: ApiItem | null;
  onSelectStrain: (strain: ApiItem) => void;
  t: AppText;
  writable: boolean;
}) {
  const thai = t === text.th;
  const [items, setItems] = useState<ApiItem[]>([]);
  const [form, setForm] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState<ApiItem | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [sites, setSites] = useState<ApiItem[]>([]);
  const [parents, setParents] = useState<ApiItem[]>([]);
  const config = masterConfig[resource];
  const editFields = strain ? [{ key: "strainId", label: "Strain", required: true }, ...config.fields] : config.fields;
  const load = useCallback(() => {
    setLoading(true);
    setError("");
    setLoadFailed(false);
    void Promise.all([
      listMasterRecords(resource, strain),
      resource === "fish-boxes" ? get("/sites") : null,
      strain ? listMasterRecords("donor-strains", null) : lotParent ? listMasterRecords(lotParent, null) : [],
    ])
      .then(([records, siteData, parentRecords]) => {
        setItems(records);
        setSites(siteData?.items ?? []);
        setParents(parentRecords);
      })
      .catch((e: Error) => {
        setError(e.message);
        setLoadFailed(true);
      })
      .finally(() => setLoading(false));
  }, [resource, strain, lotParent]);
  useEffect(load, [load]);
  useEffect(() => {
    if (!loadFailed) return;
    window.addEventListener("online", load);
    return () => window.removeEventListener("online", load);
  }, [load, loadFailed]);
  useEffect(() => {
    const refresh = (event: Event) => {
      const { path } = (event as CustomEvent<QueuedWrite>).detail;
      if (path !== `/${resource}` && !path.startsWith(`${`/${resource}`}/`)) return;
      setMessage("");
      load();
    };
    const reject = (event: Event) => {
      const detail = (event as CustomEvent<QueuedWrite>).detail;
      const path = `/${resource}`;
      if (detail.path === path || detail.path.startsWith(`${path}/`)) {
        load();
        setMessage("");
        setError(detail.lastError ?? "Queued master record rejected");
      }
    };
    window.addEventListener("chronofish:queue-drained", refresh);
    window.addEventListener("chronofish:queue-rejected", reject);
    return () => {
      window.removeEventListener("chronofish:queue-drained", refresh);
      window.removeEventListener("chronofish:queue-rejected", reject);
    };
  }, [load, resource]);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!writable || strain?.active === false) return;
    setMessage("");
    setError("");
    try {
      const payload = strain ? { ...form, strainId: String(strain.id) } : form;
      const result = await putQueue(`/${resource}`, payload);
      setForm({});
      if (result.queued) {
        setItems((current) => [{ ...form, id: `queued-${Date.now()}`, queued: true }, ...current]);
        setMessage(thai ? "บันทึกไว้แล้ว ระบบจะซิงก์อัตโนมัติ" : "Saved locally; will sync automatically");
      } else {
        setMessage("Saved");
        load();
      }
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const saveEdit = async (event: FormEvent) => {
    event.preventDefault();
    if (!writable || !editing) return;
    const previous = items;
    setMessage("");
    setError("");
    setItems((current) =>
      current.map((item) => (item.id === editing.id ? { ...item, ...editing, queued: true } : item)),
    );
    try {
      const payload = Object.fromEntries(editFields.map((field) => [field.key, editing[field.key] ?? null]));
      if (strain && payload.strainId === strain.id) delete payload.strainId;
      await putQueue(`/${resource}/${editing.id}`, payload, "application/json", "PATCH");
      if (strain && payload.strainId) setItems((current) => current.filter((item) => item.id !== editing.id));
      setEditing(null);
      setMessage("Record updated");
    } catch (e) {
      setItems(previous);
      setError((e as Error).message);
    }
  };
  const setActive = async (item: ApiItem, active: boolean) => {
    if (!writable || (active && strain?.active === false)) return;
    if (!active && !window.confirm(thai ? "เลิกใช้รายการนี้หรือไม่?" : "Inactivate this record?")) return;
    const previous = items;
    setMessage("");
    setError("");
    setItems((current) =>
      current.map((candidate) => (candidate.id === item.id ? { ...candidate, active, queued: true } : candidate)),
    );
    try {
      await putQueue(`/${resource}/${item.id}`, { active }, "application/json", "PATCH");
      setMessage(
        active ? (thai ? "เปิดใช้รายการอีกครั้งแล้ว" : "Record reactivated") : thai ? "เลิกใช้รายการแล้ว" : "Record inactivated",
      );
    } catch (e) {
      setItems(previous);
      setError((e as Error).message);
    }
  };
  const fieldEditor = (
    field: { key: string; label: string; type?: string; options?: string[]; required?: boolean; placeholder?: string },
    value: string,
    onChange: (value: string) => void,
  ) => {
    const options =
      field.key === "siteId"
        ? sites.map((site) => ({ value: String(site.id), label: String(site.code ?? site.name) }))
        : field.key === "strainId" || isLotLink(field.key)
          ? parents
              .filter((item) => item.active !== false || item.id === strain?.id)
              .map((item) => ({ value: String(item.id), label: String(item.code) }))
          : (field.options ?? []).map((option) => ({
              value: option,
              label:
                option === "NATURAL_BREEDING"
                  ? thai
                    ? "ผสมพันธุ์ตามธรรมชาติ"
                    : "Natural breeding"
                  : option === "FRESH"
                    ? thai
                      ? "สด"
                      : "Fresh"
                    : option === "CRYOPRESERVED"
                      ? thai
                        ? "แช่แข็งเก็บรักษา"
                        : "Cryopreserved"
                      : option,
            }));
    return options.length || isLotLink(field.key) ? (
      <select required={field.required} value={value} onChange={(event) => onChange(event.target.value)}>
        <option value="">{thai ? "เลือก" : "Select"}</option>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    ) : (
      <input
        required={field.required}
        placeholder={field.placeholder}
        type={field.type ?? "text"}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  };
  const formatHint = (field: { key: string }) => {
    const hint =
      resource === "recipient-egg-lots" && field.key === "label"
        ? thai
          ? "รูปแบบตามบรีฟ: [E1...] YYYY-MM-DD"
          : "Requested format: [E1...] YYYY-MM-DD"
        : resource === "csof-lots" && field.key === "lotCode"
          ? thai
            ? "รูปแบบตามบรีฟ: [ชื่อ medium] YYYY-NN"
            : "Requested format: [medium name] YYYY-NN"
          : null;
    if (lotResources[resource])
      return (
        <span className="field-hint">
          {thai
            ? "ใส่เฉพาะชื่อ เก็บวันที่และรหัสชุดไว้ในรายละเอียดล็อต"
            : "Enter just the name. Record dates and codes on the lot."}
        </span>
      );
    return hint ? <span className="field-hint">{hint}</span> : null;
  };
  const label = (field: { key: string; label: string }) =>
    thai && lotResources[resource]
      ? resource === "recipient-egg-breeds"
        ? thaiField.breedId
        : thaiField.mediumId
      : thai
        ? (thaiField[resource === "donor-strains" || field.key === "strainId" ? "strain" : field.key] ?? field.label)
        : field.label;
  return (
    <>
      <details className="management-create">
        <summary>{thai ? `เพิ่ม${thaiResource[resource]}` : `Add ${config.label}`}</summary>
        <form className="form-card form-card--inline" onSubmit={submit}>
          {config.fields.map((field) => (
            <label key={field.key}>
              {label(field)}
              {fieldEditor(field, form[field.key] ?? "", (value) => setForm({ ...form, [field.key]: value }))}
              {formatHint(field)}
            </label>
          ))}
          <RecordingOperator />
          <button className="button button--primary" type="submit" disabled={!writable || strain?.active === false}>
            {thai ? `เพิ่ม${thaiResource[resource]}` : "Save"}
          </button>
        </form>
      </details>
      {editing && (
        <form className="form-card" onSubmit={saveEdit}>
          <h3>{thai ? `แก้ไข${thaiResource[resource]}` : `Edit ${config.label}`}</h3>
          {editFields.map((field) => (
            <label key={field.key}>
              {label(field)}
              {fieldEditor(field, String(editing[field.key] ?? ""), (value) =>
                setEditing({ ...editing, [field.key]: value }),
              )}
              {formatHint(field)}
            </label>
          ))}
          <div className="button-row">
            <RecordingOperator />
            <button className="button button--primary" disabled={!writable}>
              {thai ? "บันทึกการแก้ไข" : "Save changes"}
            </button>
            <button className="button button--secondary" type="button" onClick={() => setEditing(null)}>
              {thai ? "ยกเลิก" : "Cancel"}
            </button>
          </div>
        </form>
      )}
      {message && (
        <p className="notice" role="status">
          {message}
        </p>
      )}
      {error && <ErrorMessage message={error} toast />}
      {loading ? (
        <p className="notice" role="status">
          {thai ? "กำลังโหลดข้อมูล…" : "Loading master data…"}
        </p>
      ) : loadFailed ? (
        <button className="button button--secondary" type="button" onClick={load}>
          {thai ? "ลองอีกครั้ง" : "Retry"}
        </button>
      ) : items.length === 0 ? (
        <Empty message={thai ? "ยังไม่มีรายการในหมวดนี้" : "No master records"} />
      ) : (
        <div className="list">
          {items.map((item) => (
            <div className="list-row" key={String(item.id)}>
              <span>
                <strong>
                  {String(
                    item.name ??
                      item.code ??
                      item.label ??
                      item.lotCode ??
                      item.boxCode ??
                      item.batchCode ??
                      (thai ? "ชุดเซลล์ผู้ให้" : "Donor batch"),
                  )}
                </strong>
                {resource !== "donor-strains" && !lotResources[resource] && (
                  <small>
                    {config.fields
                      .map((field) => {
                        const value = isLotLink(field.key)
                          ? (parents.find((entry) => entry.id === item[field.key])?.code ?? item.breed)
                          : item[field.key];
                        return `${label(field)}: ${String(value ?? "—")}`;
                      })
                      .join(" · ")}
                  </small>
                )}
              </span>
              <span>
                <span className="pill">
                  {item.active === false ? (thai ? "เลิกใช้แล้ว" : "inactive") : thai ? "กำลังใช้งาน" : "active"}
                </span>
                {resource === "donor-strains" && (
                  <button
                    className="inline-action"
                    type="button"
                    disabled={String(item.id).startsWith("queued-")}
                    onClick={() => onSelectStrain(item)}
                  >
                    {thai ? "จัดการชุดเซลล์ผู้ให้" : "Manage batches"}
                  </button>
                )}
                <button
                  className="inline-action"
                  type="button"
                  disabled={!writable || String(item.id).startsWith("queued-")}
                  onClick={() => setEditing(item)}
                >
                  {thai ? "แก้ไข" : "Edit"}
                </button>
                {item.active !== false && (
                  <button
                    className="inline-action inline-action--danger"
                    type="button"
                    disabled={!writable || String(item.id).startsWith("queued-")}
                    onClick={() => void setActive(item, false)}
                  >
                    {thai ? "เลิกใช้" : "Inactivate"}
                  </button>
                )}
                {item.active === false && supportsReactivation(resource) && (
                  <button
                    className="inline-action"
                    type="button"
                    disabled={!writable || strain?.active === false}
                    onClick={() => void setActive(item, true)}
                  >
                    {thai ? "เปิดใช้อีกครั้ง" : "Reactivate"}
                  </button>
                )}
              </span>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
