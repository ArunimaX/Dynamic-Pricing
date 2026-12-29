import { useEffect, useMemo, useState } from "react";
import {
  api,
  ApiError,
  type EmployeeSubmission,
  type PrincipalInfo,
  type SubmissionPriority,
  type SubmissionType,
} from "../api";
import { toast } from "../components";
import { useApi } from "../useApi";

const SUBMISSION_TYPES: { value: SubmissionType; label: string }[] = [
  { value: "COMPETITOR_PRICE_OBSERVATION", label: "Competitor price observation" },
  { value: "CUSTOMER_FEEDBACK", label: "Customer feedback" },
  { value: "PROMOTION_PERFORMANCE", label: "Promotion performance" },
  { value: "INVENTORY_ISSUE", label: "Inventory issue" },
  { value: "COMMODITY_PRICE_CHANGE", label: "Commodity price change" },
  { value: "SUPPLIER_CONCERN", label: "Supplier concern" },
  { value: "PRICING_OPPORTUNITY", label: "Product pricing opportunity" },
  { value: "OTHER", label: "Other commercial observation" },
];

type SaveState =
  | { kind: "idle" }
  | { kind: "saving" }
  | { kind: "saved"; at: string; message: string }
  | { kind: "submitted"; at: string; message: string }
  | { kind: "conflict"; message: string }
  | { kind: "error"; message: string };

interface DraftFormValues {
  title: string;
  description: string;
  submissionType: SubmissionType;
  category: string;
  sku: string;
  storeId: string;
  priority: SubmissionPriority;
  reason: string;
  evidenceText: string;
}

function emptyForm(defaultCategory: string): DraftFormValues {
  return {
    title: "",
    description: "",
    submissionType: "COMPETITOR_PRICE_OBSERVATION",
    category: defaultCategory,
    sku: "",
    storeId: "",
    priority: "NORMAL",
    reason: "",
    evidenceText: "",
  };
}

function formFromSubmission(s: EmployeeSubmission): DraftFormValues {
  return {
    title: s.title,
    description: s.description,
    submissionType: s.submission_type,
    category: s.category,
    sku: s.sku ?? "",
    storeId: s.store_id ?? "",
    priority: s.priority,
    reason: s.reason_for_attention ?? "",
    evidenceText: (s.evidence_refs ?? []).join("\n"),
  };
}

function serializeForm(f: DraftFormValues): string {
  return JSON.stringify({
    ...f,
    title: f.title.trim(),
    description: f.description.trim(),
    sku: f.sku.trim(),
    storeId: f.storeId.trim(),
    reason: f.reason.trim(),
    evidenceText: f.evidenceText.trim(),
  });
}

function formatTs(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function parseRefs(text: string): string[] {
  return text
    .split(/\r?\n|,/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function typeLabel(t: string): string {
  return SUBMISSION_TYPES.find((x) => x.value === t)?.label ?? t.replace(/_/g, " ");
}

function badgeClass(status: string): string {
  switch (status) {
    case "DRAFT":
      return "bg-[#edf1f6] text-[#536075]";
    case "SUBMITTED":
    case "UNDER_REVIEW":
      return "bg-[#e9edff] text-[#293d9e]";
    case "INFORMATION_REQUESTED":
      return "bg-[#fff2da] text-[#805118]";
    case "ACCEPTED":
    case "CONVERTED_TO_RECOMMENDATION":
      return "bg-[#e7f5ef] text-[#18766f]";
    case "DECLINED":
      return "bg-[#fdf2f4] text-[#a13447]";
    default:
      return "bg-[#edf1f6] text-[#536075]";
  }
}

function saveBannerClass(kind: SaveState["kind"]): string {
  switch (kind) {
    case "saving":
      return "border-[#d3dcfb] bg-[#f2f4ff] text-[#293d9e]";
    case "saved":
    case "submitted":
      return "border-[#b8dfd4] bg-[#e7f5ef] text-[#18766f]";
    case "conflict":
      return "border-[#f2d39c] bg-[#fff2da] text-[#805118]";
    case "error":
      return "border-[#ebcdd3] bg-[#fdf2f4] text-[#a13447]";
    default:
      return "";
  }
}

export function Submissions({ principal }: { principal?: PrincipalInfo | null }) {
  const perms = new Set(principal?.permissions ?? []);
  const canCreate = perms.has("save_draft") && perms.has("submit_observation");
  const allowedCats = useMemo(
    () => principal?.allowed_categories ?? ["cooking_oils", "snacks", "beverages"],
    [principal?.allowed_categories],
  );
  const defaultCat = allowedCats[0] ?? "cooking_oils";

  const [form, setForm] = useState<DraftFormValues>(() => emptyForm(defaultCat));
  const [baseline, setBaseline] = useState<string>(() => serializeForm(emptyForm(defaultCat)));
  const [editingDraftId, setEditingDraftId] = useState<string | null>(null);
  const [editingVersion, setEditingVersion] = useState<number | null>(null);
  const [lastSavedAt, setLastSavedAt] = useState<string | null>(null);
  const [saveState, setSaveState] = useState<SaveState>({ kind: "idle" });

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [responseText, setResponseText] = useState("");

  const list = useApi(
    () => (canCreate ? api.submissions.mine() : Promise.resolve(null)),
    [principal?.actor_id ?? "", canCreate],
  );
  const detail = useApi(
    () => (canCreate && selectedId ? api.submissions.get(selectedId) : Promise.resolve(null)),
    [selectedId, canCreate],
  );

  const isDirty = serializeForm(form) !== baseline;

  // Warn before accidentally closing/refreshing the browser tab with unsaved draft changes.
  useEffect(() => {
    if (!isDirty) return;
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [isDirty]);

  // Keep category within allowed scope when principal info arrives.
  useEffect(() => {
    if (!allowedCats.includes(form.category) && !editingDraftId) {
      const next = emptyForm(defaultCat);
      setForm(next);
      setBaseline(serializeForm(next));
    }
  }, [allowedCats, defaultCat, editingDraftId, form.category]);

  if (!canCreate) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[24px]">
        <h1 className="text-[24px] font-semibold text-[#171e31]">My Submissions</h1>
        <p className="mt-[6px] text-[14px] text-[#536075]">
          Your current role ({principal?.role ?? "unknown"}) does not have permission to create or submit employee observations.
        </p>
      </div>
    );
  }

  const org = principal?.org_hierarchy;
  const routedManager = org?.responsible_manager_by_category?.[form.category] ?? null;
  const routedDirector = org?.authorizing_director_by_category?.[form.category] ?? null;

  function confirmDiscardIfDirty(): boolean {
    if (!isDirty) return true;
    return window.confirm("You have unsaved draft changes. Discard them?");
  }

  function startNewDraft() {
    if (!confirmDiscardIfDirty()) return;
    const next = emptyForm(defaultCat);
    setForm(next);
    setBaseline(serializeForm(next));
    setEditingDraftId(null);
    setEditingVersion(null);
    setLastSavedAt(null);
    setSaveState({ kind: "idle" });
    setError(null);
  }

  function loadDraftIntoEditor(s: EmployeeSubmission, force = false) {
    if (!force && editingDraftId === s.submission_id) return;
    if (!force && !confirmDiscardIfDirty()) return;
    const next = formFromSubmission(s);
    setForm(next);
    setBaseline(serializeForm(next));
    setEditingDraftId(s.submission_id);
    setEditingVersion(s.version);
    setLastSavedAt(s.updated_at);
    setSelectedId(s.submission_id);
    setSaveState({ kind: "idle" });
    setError(null);
  }

  async function reloadEditingDraft() {
    if (!editingDraftId) return;
    setBusy(true);
    setError(null);
    try {
      const fresh = await api.submissions.get(editingDraftId);
      if (fresh.status === "DRAFT") {
        loadDraftIntoEditor(fresh, true);
        setSaveState({ kind: "saved", at: fresh.updated_at, message: `Reloaded latest draft version (v${fresh.version}).` });
      } else {
        setEditingDraftId(null);
        setEditingVersion(null);
        setSaveState({ kind: "idle" });
        setSelectedId(fresh.submission_id);
        toast(`This record is now ${fresh.status.replace(/_/g, " ")} and can no longer be edited.`);
      }
      list.reload();
      detail.reload();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function saveOrSubmit(submitNow: boolean) {
    setBusy(true);
    setError(null);
    setSaveState({ kind: "saving" });
    const payload = {
      title: form.title.trim(),
      description: form.description.trim(),
      submission_type: form.submissionType,
      category: form.category,
      sku: form.sku.trim() || null,
      store_id: form.storeId.trim() || null,
      priority: form.priority,
      reason_for_attention: form.reason.trim(),
      evidence_refs: parseRefs(form.evidenceText),
    };

    try {
      let saved: EmployeeSubmission;
      if (editingDraftId && editingVersion !== null) {
        saved = await api.submissions.updateDraft(editingDraftId, {
          expected_version: editingVersion,
          ...payload,
        });
      } else {
        saved = await api.submissions.createDraft(payload);
      }

      if (submitNow) {
        const submitted = await api.submissions.submit(saved.submission_id, saved.version);
        const nextEmpty = emptyForm(defaultCat);
        setForm(nextEmpty);
        setBaseline(serializeForm(nextEmpty));
        setEditingDraftId(null);
        setEditingVersion(null);
        setLastSavedAt(submitted.updated_at);
        setSelectedId(submitted.submission_id);
        setSaveState({
          kind: "submitted",
          at: submitted.updated_at,
          message: `Submission successful — routed to ${submitted.assigned_manager_id ?? "responsible Pricing Manager"}.`,
        });
        toast("Observation submitted for Pricing Manager review.");
      } else {
        const nextLoaded = formFromSubmission(saved);
        setForm(nextLoaded);
        setBaseline(serializeForm(nextLoaded));
        setEditingDraftId(saved.submission_id);
        setEditingVersion(saved.version);
        setLastSavedAt(saved.updated_at);
        setSelectedId(saved.submission_id);
        setSaveState({
          kind: "saved",
          at: saved.updated_at,
          message: `Saved draft (v${saved.version}).`,
        });
        toast("Draft saved.");
      }
      list.reload();
      detail.reload();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const msg = e.message || "Conflict detected — this draft was modified elsewhere. Reload the latest version before saving.";
        setSaveState({ kind: "conflict", message: `Conflict detected: ${msg}` });
        setError(msg);
      } else {
        const msg = e instanceof ApiError ? e.message : (e as Error).message;
        setSaveState({ kind: "error", message: `Save failed: ${msg}` });
        setError(msg);
      }
    } finally {
      setBusy(false);
    }
  }

  async function submitExisting(s: EmployeeSubmission) {
    setBusy(true);
    setError(null);
    setSaveState({ kind: "saving" });
    try {
      const submitted = await api.submissions.submit(s.submission_id, s.version);
      if (editingDraftId === s.submission_id) {
        const nextEmpty = emptyForm(defaultCat);
        setForm(nextEmpty);
        setBaseline(serializeForm(nextEmpty));
        setEditingDraftId(null);
        setEditingVersion(null);
      }
      setLastSavedAt(submitted.updated_at);
      setSaveState({
        kind: "submitted",
        at: submitted.updated_at,
        message: `Submission successful — routed to ${submitted.assigned_manager_id ?? "responsible Pricing Manager"}.`,
      });
      toast("Observation submitted for Pricing Manager review.");
      list.reload();
      detail.reload();
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : (e as Error).message;
      if (e instanceof ApiError && e.status === 409) {
        setSaveState({ kind: "conflict", message: `Conflict detected: ${msg}` });
      } else {
        setSaveState({ kind: "error", message: `Submission failed: ${msg}` });
      }
      setError(msg);
    } finally {
      setBusy(false);
    }
  }

  async function deleteDraft(s: EmployeeSubmission) {
    setBusy(true);
    setError(null);
    try {
      await api.submissions.deleteDraft(s.submission_id);
      toast("Draft deleted.");
      if (selectedId === s.submission_id) setSelectedId(null);
      if (editingDraftId === s.submission_id) {
        const nextEmpty = emptyForm(defaultCat);
        setForm(nextEmpty);
        setBaseline(serializeForm(nextEmpty));
        setEditingDraftId(null);
        setEditingVersion(null);
        setLastSavedAt(null);
        setSaveState({ kind: "idle" });
      }
      list.reload();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function sendResponse(s: EmployeeSubmission) {
    if (responseText.trim().length < 3) return;
    setBusy(true);
    setError(null);
    try {
      await api.submissions.respond(s.submission_id, responseText.trim(), s.version);
      toast("Response sent — returned to manager review.");
      setResponseText("");
      list.reload();
      detail.reload();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const items = list.data?.items ?? [];
  const active = detail.data;
  const formValid = form.title.trim().length >= 3 && form.description.trim().length >= 10;

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      <div className="flex flex-wrap items-end justify-between gap-[12px]">
        <div>
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31]">My Submissions</h1>
          <p className="text-[15px] text-[#536075]">
            Draft commercial observations, edit saved drafts, and submit them into your category&apos;s Pricing Manager review queue. Observations never change prices automatically.
          </p>
        </div>
        <button
          type="button"
          onClick={startNewDraft}
          className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff]"
        >
          + New Draft
        </button>
      </div>

      {saveState.kind !== "idle" && (
        <div
          role={saveState.kind === "error" || saveState.kind === "conflict" ? "alert" : "status"}
          className={`flex flex-wrap items-center justify-between gap-[10px] rounded-[10px] border border-solid p-[12px] text-[13px] font-medium ${saveBannerClass(saveState.kind)}`}
        >
          <span>
            {saveState.kind === "saving" && "Saving…"}
            {saveState.kind === "saved" && `${saveState.message} Last saved: ${formatTs(saveState.at)}`}
            {saveState.kind === "submitted" && `${saveState.message} (${formatTs(saveState.at)})`}
            {saveState.kind === "conflict" && saveState.message}
            {saveState.kind === "error" && saveState.message}
          </span>
          {saveState.kind === "conflict" && editingDraftId && (
            <button
              type="button"
              disabled={busy}
              onClick={() => void reloadEditingDraft()}
              className="cursor-pointer rounded-[6px] border border-solid border-[#805118] bg-white px-[10px] py-[4px] text-[12px] font-semibold text-[#805118]"
            >
              Reload latest version
            </button>
          )}
        </div>
      )}

      {error && saveState.kind === "idle" && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] text-[#a13447]">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-[18px] xl:grid-cols-[440px_1fr]">
        {/* Create / Edit Draft Form */}
        <section className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[18px]">
          <div className="flex flex-wrap items-center justify-between gap-[8px]">
            <div>
              <h2 className="text-[18px] font-semibold text-[#171e31]">
                {editingDraftId ? `Editing Draft (${editingDraftId.slice(0, 8)} · v${editingVersion})` : "New Observation / Note"}
              </h2>
              {lastSavedAt && (
                <p className="text-[11px] text-[#68748a]">Last saved: {formatTs(lastSavedAt)}</p>
              )}
            </div>
            {isDirty && (
              <span className="inline-flex rounded-full bg-[#fff2da] px-[8px] py-[2px] text-[11px] font-semibold text-[#805118]">
                Unsaved changes
              </span>
            )}
          </div>

          <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
            Title
            <input
              value={form.title}
              onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))}
              placeholder="Short summary (min 3 chars)"
              className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[8px] font-sans text-[13px] text-[#171e31]"
            />
          </label>
          <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
            Observation / Description
            <textarea
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              rows={3}
              placeholder="Describe what you observed and its commercial impact (min 10 chars)…"
              className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[8px] font-sans text-[13px] text-[#171e31]"
            />
          </label>
          <div className="grid grid-cols-1 gap-[10px] sm:grid-cols-2">
            <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
              Type
              <select
                value={form.submissionType}
                onChange={(e) => setForm((f) => ({ ...f, submissionType: e.target.value as SubmissionType }))}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[7px] font-sans text-[12px] text-[#171e31]"
              >
                {SUBMISSION_TYPES.map((t) => (
                  <option key={t.value} value={t.value}>{t.label}</option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
              Category
              <select
                value={form.category}
                onChange={(e) => setForm((f) => ({ ...f, category: e.target.value }))}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[7px] font-sans text-[12px] text-[#171e31]"
              >
                {allowedCats.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
            </label>
          </div>
          <div className="grid grid-cols-1 gap-[10px] sm:grid-cols-3">
            <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
              SKU (optional)
              <input
                value={form.sku}
                onChange={(e) => setForm((f) => ({ ...f, sku: e.target.value }))}
                placeholder="OIL-001"
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[7px] text-[12px]"
              />
            </label>
            <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
              Store (optional)
              <input
                value={form.storeId}
                onChange={(e) => setForm((f) => ({ ...f, storeId: e.target.value }))}
                placeholder="ST-M01"
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[7px] text-[12px]"
              />
            </label>
            <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
              Priority
              <select
                value={form.priority}
                onChange={(e) => setForm((f) => ({ ...f, priority: e.target.value as SubmissionPriority }))}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[7px] text-[12px]"
              >
                <option value="LOW">Low</option>
                <option value="NORMAL">Normal</option>
                <option value="HIGH">High</option>
                <option value="URGENT">Urgent</option>
              </select>
            </label>
          </div>
          <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
            Reason for managerial attention
            <input
              value={form.reason}
              onChange={(e) => setForm((f) => ({ ...f, reason: e.target.value }))}
              placeholder="Why should pricing review this?"
              className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[7px] text-[12px]"
            />
          </label>
          <label className="flex flex-col gap-[4px] text-[12px] font-semibold text-[#4c5568]">
            Evidence references (comma or newline separated)
            <textarea
              value={form.evidenceText}
              onChange={(e) => setForm((f) => ({ ...f, evidenceText: e.target.value }))}
              rows={2}
              placeholder="Shelf photo ref, competitor flyer ID…"
              className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[7px] text-[12px]"
            />
          </label>

          {/* Server-controlled organizational routing (read-only) */}
          {(routedManager || routedDirector) && (
            <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[12px] text-[#4c5568]">
              <div className="font-semibold text-[#171e31]">Server-controlled review routing ({form.category})</div>
              <div className="mt-[2px]">
                Responsible manager: <strong>{routedManager ?? "Assigned on submit"}</strong>
              </div>
              {routedDirector && (
                <div>
                  Escalation director: <strong>{routedDirector}</strong>
                </div>
              )}
            </div>
          )}

          <div className="flex flex-wrap gap-[8px] pt-[4px]">
            <button
              type="button"
              disabled={busy || !formValid}
              onClick={() => void saveOrSubmit(false)}
              className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[8px] text-[13px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff] disabled:opacity-45"
            >
              {busy ? "Saving…" : editingDraftId ? "Save Changes" : "Save Draft"}
            </button>
            <button
              type="button"
              disabled={busy || !formValid}
              onClick={() => void saveOrSubmit(true)}
              className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[8px] text-[13px] font-semibold text-white hover:bg-[#3141a0] disabled:opacity-45"
            >
              Submit for Pricing Review
            </button>
          </div>
        </section>

        {/* Submission Tracker & Detail */}
        <section className="flex flex-col gap-[14px]">
          <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[18px]">
            <div className="flex items-center justify-between">
              <h2 className="text-[18px] font-semibold text-[#171e31]">Submission History ({items.length})</h2>
              <button type="button" onClick={() => list.reload()} className="cursor-pointer border-0 bg-transparent text-[12px] font-semibold text-[#293d9e] hover:underline">
                Refresh
              </button>
            </div>
            {list.error && (
              <p role="alert" className="mt-[10px] rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[10px] text-[12px] text-[#a13447]">
                {list.error}
              </p>
            )}
            {list.loading && items.length === 0 && <p className="mt-[10px] text-[13px] text-[#536075]">Loading submissions…</p>}
            {!list.loading && !list.error && items.length === 0 && (
              <p className="mt-[10px] text-[13px] text-[#536075]">No submissions yet. Create a draft or submit your first observation.</p>
            )}
            <ul className="m-0 mt-[10px] flex list-none flex-col gap-[8px] p-0">
              {items.map((s) => (
                <li key={s.submission_id}>
                  <button
                    type="button"
                    onClick={() => {
                      if (s.status === "DRAFT") {
                        loadDraftIntoEditor(s);
                      } else {
                        setSelectedId(s.submission_id);
                      }
                    }}
                    className={`flex w-full cursor-pointer flex-wrap items-center justify-between gap-[8px] rounded-[8px] border border-solid p-[12px] text-left ${
                      selectedId === s.submission_id ? "border-[#3b4db6] bg-[#f2f4ff]" : "border-[#e2e7f0] bg-white hover:bg-[#f9fafc]"
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="text-[14px] font-semibold text-[#171e31]">{s.title}</div>
                      <div className="text-[11px] text-[#68748a]">
                        {s.submission_id.slice(0, 8)} · {s.category}{s.sku ? ` · ${s.sku}` : ""} · {typeLabel(s.submission_type)} · {s.priority} · v{s.version}
                      </div>
                      <div className="text-[11px] text-[#68748a]">
                        Updated {formatTs(s.updated_at)}
                        {s.assigned_manager_id ? ` · Assigned: ${s.assigned_manager_id}` : s.expected_manager_id ? ` · Routes to: ${s.expected_manager_id}` : ""}
                      </div>
                    </div>
                    <span className={`inline-flex rounded-full px-[8px] py-[2px] text-[11px] font-semibold ${badgeClass(s.status)}`}>
                      {s.status.replace(/_/g, " ")}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </div>

          {active && (
            <div className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[18px]">
              <div className="flex flex-wrap items-start justify-between gap-[8px]">
                <div>
                  <h3 className="text-[18px] font-semibold text-[#171e31]">{active.title}</h3>
                  <p className="text-[12px] text-[#68748a]">
                    ID: {active.submission_id.slice(0, 8)} · {active.category}{active.sku ? ` · ${active.sku}` : ""}{active.store_id ? ` · ${active.store_id}` : ""} · {typeLabel(active.submission_type)} · v{active.version}
                  </p>
                  <p className="text-[11px] text-[#68748a]">
                    {active.submitted_at ? `Submitted ${formatTs(active.submitted_at)}` : "Not yet submitted"} · Last updated {formatTs(active.updated_at)}
                  </p>
                </div>
                <span className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold ${badgeClass(active.status)}`}>
                  {active.status.replace(/_/g, " ")}
                </span>
              </div>
              <p className="text-[13px] leading-[20px] text-[#4c5568]">{active.description}</p>
              <div className="rounded-[8px] bg-[#f7f9fc] p-[10px] text-[12px] text-[#4c5568]">
                <div>
                  <strong>Review assignment:</strong> {active.assigned_manager_id ?? `${active.expected_manager_id ?? "Assigned on submit"} (pending submit)`}
                </div>
                {active.authorizing_director_id && (
                  <div>
                    <strong>Escalation director:</strong> {active.authorizing_director_id}
                  </div>
                )}
                {active.reason_for_attention && (
                  <div>
                    <strong>Reason for attention:</strong> {active.reason_for_attention}
                  </div>
                )}
                {active.evidence_refs.length > 0 && (
                  <div>
                    <strong>Evidence references:</strong> {active.evidence_refs.join(", ")}
                  </div>
                )}
              </div>

              {active.linked_recommendation_id && (
                <a href={`#/decisions/${active.linked_recommendation_id}`} className="text-[12px] font-semibold text-[#293d9e] hover:underline">
                  View linked commercial recommendation →
                </a>
              )}

              {active.status === "DRAFT" && (
                <div className="flex flex-wrap gap-[8px]">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => loadDraftIntoEditor(active, true)}
                    className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#293d9e]"
                  >
                    Edit Draft
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void submitExisting(active)}
                    className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[12px] py-[7px] text-[12px] font-semibold text-white"
                  >
                    Submit for Pricing Review
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void deleteDraft(active)}
                    className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#a13447]"
                  >
                    Delete Draft
                  </button>
                </div>
              )}

              {active.status === "INFORMATION_REQUESTED" && (
                <div className="flex flex-col gap-[8px] rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[12px]">
                  <p className="text-[12px] font-semibold text-[#805118]">Manager requested additional information</p>
                  <textarea
                    value={responseText}
                    onChange={(e) => setResponseText(e.target.value)}
                    rows={2}
                    placeholder="Add your clarification or follow-up evidence…"
                    className="rounded-[8px] border border-solid border-[#e2e7f0] bg-white p-[8px] text-[12px]"
                  />
                  <button
                    type="button"
                    disabled={busy || responseText.trim().length < 3}
                    onClick={() => void sendResponse(active)}
                    className="self-start cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[12px] py-[6px] text-[12px] font-semibold text-white disabled:opacity-45"
                  >
                    Send Response
                  </button>
                </div>
              )}

              {(active.comments ?? []).length > 0 && (
                <div className="flex flex-col gap-[6px] border-0 border-t border-solid border-[#f1f4f9] pt-[10px]">
                  <h4 className="text-[12px] font-semibold text-[#536075]">Conversation &amp; Review Notes</h4>
                  {(active.comments ?? []).map((c) => (
                    <div key={c.comment_id} className="rounded-[8px] bg-[#f9fafc] p-[8px] text-[12px]">
                      <div className="font-semibold text-[#171e31]">
                        {c.author_id} <span className="font-normal text-[#68748a]">({c.comment_kind} · {formatTs(c.created_at)})</span>
                      </div>
                      <p className="mt-[2px] text-[#4c5568]">{c.body}</p>
                    </div>
                  ))}
                </div>
              )}

              {(active.transitions ?? []).length > 0 && (
                <div className="flex flex-col gap-[4px] border-0 border-t border-solid border-[#f1f4f9] pt-[10px]">
                  <h4 className="text-[12px] font-semibold text-[#536075]">Workflow History</h4>
                  <ul className="m-0 flex list-none flex-col gap-[4px] p-0 text-[11px] text-[#536075]">
                    {(active.transitions ?? []).map((t) => (
                      <li key={t.transition_id}>
                        <strong>{formatTs(t.created_at)}</strong> — {t.from_status ? `${t.from_status} → ` : ""}{t.to_status} by {t.actor_id}
                        {t.reason ? `: ${t.reason}` : ""}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
