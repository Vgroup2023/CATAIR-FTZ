"use strict";
/* Invoices: create, issue, print and track invoices for stock sold to customers.
   Uses the helpers from app.js (h, get, post, api, act, modal, formModal, tag, table, head, kv, toast, today, L, ME).
   A draft is editable; issuing gives it its number and locks it; after that only payments can be recorded, or it can be voided.
   An invoice never moves stock: goods leave the zone through the withdrawal / e214 / in-bond screens. */

const INV = { spec: null, status: "", q: "" };
const canInvoice = () => ME && ME.role !== "auditor";
const cents = (x) => Math.round((Number(x) + Number.EPSILON) * 100) / 100;
const invMoney = (n, cur) => Number(n || 0).toLocaleString(undefined, { style: "currency", currency: cur || "USD" });
const invTag = (i) => i.overdue ? tag("overdue", "bad") : i.status === "issued" && i.amount_paid > 0 ? tag("partly paid", "warn")
  : tag(i.status, { draft: "", issued: "warn", paid: "ok", void: "bad" }[i.status]);
const termsOpts = () => INV.spec.terms.map(([k, t]) => [k, t]);

/* ---------- company details printed on every invoice ---------- */
function invSettings() {
  const p = INV.spec.profile;
  formModal("Invoice settings", [
    { name: "company", label: "Company name", required: true, wide: true },
    { name: "address", label: "Address", type: "textarea", wide: true },
    { name: "contact", label: "Phone, email, website", type: "textarea", wide: true },
    { name: "tax_id", label: "Tax ID / EIN" },
    { name: "terms", label: "Default payment terms", type: "select", options: termsOpts() },
    { name: "tax_rate", label: "Default sales tax %", type: "number" },
    { name: "payment_info", label: "Payment instructions (bank, wire, remit-to)", type: "textarea", wide: true },
    { name: "notes", label: "Default note at the bottom", type: "textarea", wide: true },
  ], p, "Save settings", async (v) => { INV.spec.profile = await api("PUT", "/api/invoices/profile", v); toast("Invoice settings saved"); });
}

/* ---------- the invoice editor (new or draft) ---------- */
async function invEditor(inv, done) {
  const lots = (await get("/api/lots?stock=1")).filter((l) => l.qty_on_hand > 0);
  const prof = INV.spec.profile, cur0 = inv ? inv.currency : "USD";
  const fields = [
    { name: "bill_to_name", label: "Customer name", required: true }, { name: "bill_to_email", label: "Customer email", type: "email" },
    { name: "bill_to_address", label: "Billing address", type: "textarea", wide: true }, { name: "ship_to_address", label: "Ship-to address (if different)", type: "textarea", wide: true },
    { name: "customer_ref", label: "Customer PO / reference" }, { name: "invoice_date", label: "Invoice date", type: "date" },
    { name: "terms", label: "Payment terms", type: "select", options: termsOpts() }, { name: "due_date", label: "Due date (blank = from terms)", type: "date" },
    { name: "currency", label: "Currency", type: "select", options: INV.spec.currencies.map((c) => [c, c]) },
    { name: "notes", label: "Note printed at the bottom of the invoice", type: "textarea", wide: true },
  ];
  const vals = inv || { invoice_date: today(), terms: prof.terms, tax_rate: prof.tax_rate, notes: prof.notes, discount: 0, shipping: 0, currency: "USD" };
  const fieldGrid = h("div", { class: "fields" }, fields.map((f) => field(f, vals[f.name])));
  const customer = h("select", {}, h("option", { value: "" }, "— choose a saved customer, or type below —"),
    INV.spec.customers.map((c) => h("option", { value: c.id }, c.name)));
  customer.value = inv && inv.customer_id ? inv.customer_id : "";
  customer.addEventListener("change", () => {
    const c = INV.spec.customers.find((x) => x.id == customer.value);
    if (c) { $('[name="bill_to_name"]', form).value = c.name; if (c.address) $('[name="bill_to_address"]', form).value = c.address; }
  });
  const totals = h("div", { class: "kv" });
  const money = (n) => invMoney(n, $('[name="currency"]', form).value);
  const body = h("tbody");
  const nums = h("div", { class: "fields" }, ["discount", "shipping", "tax_rate"].map((k) => field(
    { name: k, label: { discount: "Discount (amount)", shipping: "Freight / shipping", tax_rate: "Sales tax %" }[k], type: "number" }, vals[k])));
  const recalc = () => {
    let sub = 0;
    [...body.children].forEach((tr) => {
      const a = cents((Number($('[data-k="qty"]', tr).value) || 0) * (Number($('[data-k="unit_price"]', tr).value) || 0));
      tr.querySelector(".amt").textContent = money(a); sub += a;
    });
    const disc = Number($('[name="discount"]', nums).value) || 0, ship = Number($('[name="shipping"]', nums).value) || 0, rate = Number($('[name="tax_rate"]', nums).value) || 0;
    const tax = cents((sub - disc) * rate / 100);
    totals.replaceChildren(...[["Subtotal", money(sub)], ["Discount", "−" + money(disc)], ["Tax", money(tax)], ["Freight", money(ship)], ["Total", money(sub - disc + tax + ship)]]
      .map(([k, v]) => h("div", {}, h("span", {}, k), h("b", {}, v))));
  };
  const addRow = (ln = {}) => {
    const lot = h("select", { "data-k": "lot_id" }, h("option", { value: "" }, "— other / service —"),
      lots.map((l) => h("option", { value: l.id }, `${l.lot_no} · ${l.description || ""} · ${qty(l.qty_on_hand)} ${l.uom || ""} on hand`)));
    lot.value = ln.lot_id || "";
    const inp = (k, type, extra) => h("input", { "data-k": k, type, step: type === "number" ? "any" : null, value: ln[k] ?? "", ...extra });
    const tr = h("tr", {}, h("td", {}, lot), h("td", {}, inp("description", "text", { maxlength: 300 })), h("td", {}, inp("qty", "number", { style: "width:90px" })),
      h("td", {}, inp("uom", "text", { style: "width:64px", maxlength: 12 })), h("td", {}, inp("unit_price", "number", { style: "width:110px" })),
      h("td", { class: "num amt" }, ""), h("td", {}, h("button", { type: "button", class: "sm", onclick: () => { tr.remove(); recalc(); } }, "✕")));
    tr._part = ln.part_no || "";
    lot.addEventListener("change", () => {
      const l = lots.find((x) => x.id == lot.value); if (!l) { tr._part = ""; return; }
      tr._part = l.part_no || ""; $('[data-k="description"]', tr).value = l.description || ""; $('[data-k="uom"]', tr).value = l.uom || "";
      if (!$('[data-k="qty"]', tr).value) $('[data-k="qty"]', tr).value = l.qty_on_hand;
      recalc();
    });
    body.append(tr);
  };
  (inv && inv.lines.length ? inv.lines : [{}]).forEach(addRow);
  const errBox = h("div");
  const save = h("button", { class: "primary", type: "submit" }, "Save draft");
  const form = h("form", {}, h("label", { class: "wide" }, "Saved customer", customer), fieldGrid,
    h("h2", {}, "Items sold"),
    h("p", { class: "sub" }, "Pick a lot from Zone Inventory, or leave it as “other” for freight, services or anything not in stock. Saving an invoice does not remove stock from the zone."),
    h("table", {}, h("thead", {}, h("tr", {}, ["Lot", "Description", "Qty", "UOM", "Unit price", "Amount", ""].map((t) => h("th", {}, t)))), body),
    h("button", { type: "button", class: "sm", onclick: () => { addRow(); recalc(); } }, "+ Add line"),
    nums, totals, errBox, h("div", { class: "bar" }, save));
  const close = modal(inv ? `Edit draft ${inv.display_no}` : "New invoice", form);
  form.addEventListener("input", recalc);
  recalc();
  const submit = async (ev) => {
    ev.preventDefault();
    const d = readFields(form, fields); d.customer_id = customer.value;
    for (const k of ["discount", "shipping", "tax_rate"]) d[k] = $(`[name="${k}"]`, nums).value;
    d.lines = [...body.children].map((tr) => ({ ...Object.fromEntries([...tr.querySelectorAll("[data-k]")].map((i) => [i.dataset.k, i.value])), part_no: tr._part }));
    save.disabled = true;
    try { const r = await api(inv ? "PUT" : "POST", inv ? `/api/invoices/${inv.id}` : "/api/invoices", d); close(); toast("Draft saved"); done && done(r); }
    catch (e) { save.disabled = false; if (e.errors) showErrors(errBox, e); else throw e; }
  };
  form.addEventListener("submit", submit);
}

/* ---------- one invoice ---------- */
async function invDetail(id, refresh) {
  const inv = await get(`/api/invoices/${id}`);
  const cur = inv.currency, m = (n) => invMoney(n, cur);
  let close;
  const after = (next) => { close(); refresh && refresh(); if (next) invDetail(next, refresh); };   // reopen the invoice so the next step (print, pay) is one click away
  const run = async (fn, msg, reopen = true) => { const r = await act(fn, msg); if (r) after(reopen ? (r.id || inv.id) : null); };
  const btn = (label, fn, cls = "") => h("button", { class: "sm " + cls, onclick: fn }, label);
  const acts = [btn("Print / PDF", () => window.open(`/print/invoice/${inv.id}`, "_blank", "noopener"))];
  if (canInvoice()) {
    acts.push(btn("Copy to new draft", () => run(() => post(`/api/invoices/${inv.id}/copy`), "Copied to a new draft")));
    if (inv.status === "draft") acts.unshift(
      btn("Edit", () => { close(); invEditor(inv, () => refresh && refresh()); }),
      btn("Issue invoice", () => confirm("Issue this invoice? It gets its invoice number and can no longer be edited.") && run(() => post(`/api/invoices/${inv.id}/issue`), "Invoice issued"), "primary"),
      btn("Delete draft", () => confirm("Delete this draft?") && run(() => post(`/api/invoices/${inv.id}/delete`), "Draft deleted", false), "danger"));
    if (inv.status === "issued") acts.unshift(
      btn("Record payment", () => formModal("Record payment", [
        { name: "amount", label: `Amount received (balance ${m(inv.balance)})`, type: "number", required: true },
        { name: "paid_date", label: "Date received", type: "date" }, { name: "payment_ref", label: "Reference (check no., wire ID)" }],
        { amount: inv.balance, paid_date: today() }, "Record payment", async (v) => { await post(`/api/invoices/${inv.id}/pay`, v); toast("Payment recorded"); after(inv.id); }), "primary"),
      inv.amount_paid ? null : btn("Void invoice", () => formModal("Void invoice", [{ name: "reason", label: "Why is it being voided?", type: "textarea", wide: true, required: true }], {}, "Void invoice",
        async (v) => { await post(`/api/invoices/${inv.id}/void`, v); toast("Invoice voided"); after(inv.id); }), "danger"));
  }
  const body = h("div", {},
    h("div", { class: "bar" }, h("h1", { class: "grow" }, inv.display_no), invTag(inv)),
    inv.warnings.map((w) => h("div", { class: "alert" }, w)),
    kv([["Customer", inv.bill_to_name], ["Customer PO / ref.", inv.customer_ref], ["Invoice date", inv.invoice_date], ["Due date", inv.due_date],
      ["Terms", (INV.spec.terms.find(([k]) => k === inv.terms) || [])[1]], ["Created by", inv.created_by],
      inv.status === "void" ? ["Voided because", inv.void_reason] : null, inv.paid_date ? ["Last payment", `${inv.paid_date} ${inv.payment_ref || ""}`] : null].filter(Boolean)),
    table([{ h: "#", k: "line_no" }, { h: "Lot", f: (l) => l.lot_no || "" }, { h: "Description", k: "description" }, { h: "Qty", f: (l) => qty(l.qty), num: true }, { h: "UOM", k: "uom" },
      { h: "Unit price", f: (l) => m(l.unit_price), num: true }, { h: "Amount", f: (l) => m(l.amount), num: true }], inv.lines),
    h("div", { class: "kv" }, [["Subtotal", inv.subtotal], ["Discount", -inv.discount], [`Tax (${inv.tax_rate}%)`, inv.tax], ["Freight", inv.shipping], ["Total", inv.total],
      ...(inv.status === "issued" || inv.status === "paid" ? [["Paid", inv.amount_paid], ["Balance due", inv.balance]] : [])].map(([k, v]) => h("div", {}, h("span", {}, k), h("b", {}, m(v))))),
    h("div", { class: "bar" }, acts));
  close = modal("Invoice", body);
}

/* ---------- the Invoices screen ---------- */
VIEWS.invoices = async () => {
  INV.spec = await get("/api/invoices/spec");
  const box = h("div"), stats = h("div", { class: "grid" });
  const draw = async () => {
    const all = await get("/api/invoices");
    const open = all.filter((i) => i.status === "issued"), month = today().slice(0, 7);
    const sum = (l, k) => l.reduce((a, i) => a + (i[k] || 0), 0);
    stats.replaceChildren(
      ...[[invMoney(sum(open, "balance")), "outstanding (issued, unpaid)"], [invMoney(sum(open.filter((i) => i.overdue), "balance")), "overdue"],
        [invMoney(sum(all.filter((i) => ["issued", "paid"].includes(i.status) && (i.invoice_date || "").startsWith(month)), "total")), "invoiced this month"],
        [all.filter((i) => i.status === "draft").length, "drafts"]].map(([v, t]) => h("div", { class: "stat" }, h("b", {}, v), h("span", {}, t))));
    const q = INV.q.toLowerCase();
    const shown = all.filter((i) => (!INV.status || (INV.status === "overdue" ? i.overdue : i.status === INV.status))
      && (!q || [i.bill_to_name, i.inv_no, i.customer_ref].some((x) => (x || "").toLowerCase().includes(q))));
    box.replaceChildren(h("div", { class: "card" }, table([
      { h: "Invoice", f: (i) => h("b", {}, i.display_no) }, { h: "Customer", k: "bill_to_name" }, { h: "PO / ref.", k: "customer_ref" }, { h: "Date", k: "invoice_date" }, { h: "Due", k: "due_date" },
      { h: "Total", f: (i) => invMoney(i.total, i.currency), num: true }, { h: "Balance", f: (i) => i.status === "issued" ? invMoney(i.balance, i.currency) : "", num: true },
      { h: "Status", f: invTag }], shown, (i) => invDetail(i.id, draw), "No invoices yet. Choose + New invoice to create the first one.")));
  };
  const status = h("select", { style: "max-width:200px", onchange: (e) => { INV.status = e.target.value; draw(); } },
    [["", "All invoices"], ["draft", "Drafts"], ["issued", "Issued (open)"], ["overdue", "Overdue"], ["paid", "Paid"], ["void", "Void"]].map(([v, t]) => h("option", { value: v }, t)));
  status.value = INV.status;
  const search = h("input", { placeholder: "Search customer, number or PO", style: "max-width:260px", value: INV.q, oninput: (e) => { INV.q = e.target.value.trim(); clearTimeout(search._t); search._t = setTimeout(draw, 250); } });
  await draw();
  return h("div", {},
    head("Invoices", "Bill customers for inventory sold. Issued invoices are numbered in sequence and locked; every change is in the audit log.", status, search,
      isAdmin() ? h("button", { onclick: invSettings }, "Invoice settings") : null,
      canInvoice() ? h("button", { class: "primary", onclick: () => invEditor(null, (r) => invDetail(r.id, draw)) }, "+ New invoice") : null),
    !INV.spec.profile.company ? h("div", { class: "alert" }, isAdmin() ? "Set your company name and payment details under Invoice settings before issuing the first invoice."
      : "Ask an administrator to set the company details under Invoice settings before invoices can be issued.") : null,
    stats, box);
};
