"use strict";
/* Platform console (vendor staff only): clients, plans, subscription status, their administrators. It never shows any client's business records.
   Uses the helpers from app.js (h, get, post, api, act, modal, formModal, tag, table, head, kv, toast, refresh). */

const PLAT = { data: null };
const platStatusTag = (s) => tag(s.replace("_", " "), { trial: "warn", active: "ok", past_due: "warn", expired: "bad", suspended: "bad", canceled: "bad" }[s]);
const slugify = (t) => t.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32);
function strongPassword() {                                  // 16 characters from a random source, easy to read out loud (no look-alikes)
  const set = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789", bytes = crypto.getRandomValues(new Uint8Array(16));
  return [...bytes].map((b) => set[b % set.length]).join("") + "-9a";
}
const copyText = (t) => navigator.clipboard && navigator.clipboard.writeText(t).then(() => toast("Copied"), () => {});

function showCredentials(c) {
  const line = (k, v) => h("div", {}, h("span", {}, k), h("b", {}, v));
  const text = `Company code: ${c.slug}\nUser name: ${c.username}\nPassword: ${c.password}\nSign in at: ${location.origin}`;
  modal("Client created", h("div", {},
    h("div", { class: "alert ok" }, "Send these sign-in details to the client's administrator. The password is shown only now."),
    h("div", { class: "kv" }, line("Company code", c.slug), line("User name", c.username), line("Password", c.password), line("Address", location.origin)),
    h("div", { class: "bar" }, h("button", { class: "primary", onclick: () => copyText(text) }, "Copy details"))), { narrow: true });
}

function newClient() {
  const f = [
    { name: "name", label: "Client name", required: true }, { name: "slug", label: "Company code (sign-in)", required: true },
    { name: "plan", label: "Plan", type: "select", options: PLAT.data.plans.map((p) => [p.id, p.label]) },
    { name: "status", label: "Starts as", type: "select", options: [["trial", "Free trial"], ["active", "Active subscription"]] },
    { name: "trial_days", label: "Trial length (days)", type: "number" },
    { name: "admin_username", label: "First administrator: user name", required: true }, { name: "admin_email", label: "Administrator email", type: "email" },
    { name: "admin_password", label: "Initial password", required: true },
  ];
  formModal("New client", f, { plan: "professional", status: "trial", trial_days: PLAT.data.trial_days, admin_username: "admin", admin_password: strongPassword() }, "Create client", async (v) => {
    const r = await post("/api/platform/orgs", v);
    showCredentials({ slug: r.slug, username: v.admin_username, password: v.admin_password });
    refresh();
  });
  const form = document.querySelector(".modal form"), name = form.querySelector('[name="name"]'), slug = form.querySelector('[name="slug"]');
  name.addEventListener("input", () => { if (!slug.dataset.touched) slug.value = slugify(name.value); });
  slug.addEventListener("input", () => { slug.dataset.touched = "1"; });
}

function editClient(o) {
  const f = [
    { name: "name", label: "Client name" }, { name: "plan", label: "Plan", type: "select", options: PLAT.data.plans.map((p) => [p.id, p.label]) },
    { name: "status", label: "Status", type: "select", options: PLAT.data.statuses.map((s) => [s, s.replace("_", " ")]) },
    { name: "seats", label: "User seats (blank = the plan's)", type: "number" }, { name: "trial_ends", label: "Trial ends", type: "date" },
    { name: "period_end", label: "Paid up to", type: "date" }, { name: "notes", label: "Notes (private to you)", type: "textarea", wide: true },
  ];
  formModal(`${o.name} (${o.slug})`, f, o, "Save", async (v) => { await api("PUT", `/api/platform/orgs/${o.id}`, v); toast("Client updated"); refresh(); });
}

async function clientUsers(o) {
  const users = await get(`/api/platform/orgs/${o.id}/users`);
  const setPw = (u) => formModal(`New password for ${u.username}`, [{ name: "password", label: "New password", required: true }], { password: strongPassword() }, "Set password",
    async (v) => { await post(`/api/platform/orgs/${o.id}/users/${u.id}/password`, v); toast("Password set"); });
  let close = () => {};
  const reopen = () => { close(); clientUsers(o); };
  close = modal(`${o.name}: accounts`, h("div", {}, h("p", { class: "sub" }, "Support actions are recorded in the platform activity log."),
    table([{ h: "User", k: "username" }, { h: "Email", k: "email" }, { h: "Group", k: "role" }, { h: "Status", f: (u) => tag(u.active ? "active" : "disabled", u.active ? "ok" : "bad") },
      { h: "2FA", f: (u) => (u.mfa ? tag("on", "ok") : "") }, { h: "Last sign-in", k: "last_login" },
      { h: "", f: (u) => h("span", {}, h("button", { class: "sm", onclick: () => setPw(u) }, "Set password"), " ",
        h("button", { class: "sm", onclick: async () => { if (await act(() => post(`/api/platform/orgs/${o.id}/users/${u.id}/${u.active ? "disable" : "enable"}`))) reopen(); } }, u.active ? "Disable" : "Enable"),
        u.mfa ? h("button", { class: "sm danger", onclick: async () => { if (confirm(`Reset two-factor sign-in for ${u.username}?`) && await act(() => post(`/api/platform/orgs/${o.id}/users/${u.id}/reset-2fa`), "Two-factor reset")) reopen(); } }, "Reset 2FA") : null) }], users)));
}

VIEWS.clients = async () => {
  if (!ME.platform) throw { errors: ["Platform administrators only"] };
  PLAT.data = await get("/api/platform/overview");
  const orgs = PLAT.data.orgs, by = (s) => orgs.filter((o) => o.effective_status === s).length;
  const stat = (v, t) => h("div", { class: "stat" }, h("b", {}, v), h("span", {}, t));
  return h("div", {}, head("Clients", "Everyone who subscribes. Each client has its own separate database, its own users and its own plan.",
    h("button", { class: "primary", onclick: newClient }, "+ New client")),
    h("div", { class: "grid" }, stat(orgs.length, "clients"), stat(by("active"), "active"), stat(by("trial"), "on trial"), stat(by("past_due"), "payment overdue"),
      stat(by("expired") + by("suspended") + by("canceled"), "blocked")),
    h("div", { class: "card" }, table([
      { h: "Client", f: (o) => h("span", {}, h("b", {}, o.name), h("div", { class: "sub", style: "margin:0" }, o.slug)) },
      { h: "Plan", f: (o) => (PLAT.data.plans.find((p) => p.id === o.plan) || {}).label || o.plan },
      { h: "Status", f: (o) => platStatusTag(o.effective_status) },
      { h: "Users", f: (o) => `${o.usage.users} / ${o.usage.seats == null ? "∞" : o.usage.seats}`, num: true },
      { h: "Trial ends", k: "trial_ends" }, { h: "Paid up to", k: "period_end" }, { h: "Last sign-in", f: (o) => (o.usage.last_login || "").replace("T", " ") },
      { h: "", f: (o) => h("span", {}, h("button", { class: "sm", onclick: () => editClient(o) }, "Edit"), " ", h("button", { class: "sm", onclick: () => clientUsers(o) }, "Accounts")) }], orgs)),
    h("h2", {}, "Plans"), h("div", { class: "card" }, h("table", {}, h("tr", {}, ["Plan", "User seats", "Includes"].map((t) => h("th", {}, t))),
      PLAT.data.plans.map((p) => h("tr", {}, h("td", {}, h("b", {}, p.label)), h("td", {}, p.seats == null ? "Unlimited" : p.seats), h("td", {}, p.features.join(", ")))))),
    h("p", { class: "sub" }, "Plans are set in the application (ftz/tenancy.py). Moving a client between plans takes effect at once; a client cannot be moved to a plan with fewer seats than it has active users."));
};

VIEWS.platformaudit = async () => {
  if (!ME.platform) throw { errors: ["Platform administrators only"] };
  const log = await get("/api/platform/audit");
  return h("div", {}, head("Platform activity", "Sign-ins and account changes across all clients, and everything done in this console. The log cannot be edited or deleted."),
    h("div", { class: "card" }, table([{ h: "When", k: "ts" }, { h: "Client", k: "org" }, { h: "User", k: "user" }, { h: "Action", k: "action" },
      { h: "Entity", f: (r) => `${r.entity} #${r.entity_id}` }, { h: "Detail", k: "detail" }], log)));
};
