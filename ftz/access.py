"""User groups (roles) inside a client, and what each may open and change.

A route belongs to a module (see PATHS). A role can READ some modules and WRITE some. Reference data every screen needs (lookups, dashboard,
the training guide) is open to everyone signed in. Anything a role may not use is refused by the server, not only hidden in the menu.
"""
import re

ALL = "*"
ROLE_LABELS = {
    "admin": "Administrator", "compliance": "Compliance officer", "warehouse": "Warehouse", "accounts": "Accounts / sales",
    "user": "Standard user", "auditor": "Auditor (read-only)", "platform_admin": "Platform administrator",
}
ROLE_HELP = {
    "admin": "Everything, including users, setup, integrations and the company details on invoices.",
    "compliance": "Admissions, CATAIR filing, in-bond, permits and documents. Can view inventory, reports and the audit log.",
    "warehouse": "Inventory, withdrawals, in-bond movements, zone activity and documents. Can view admissions and permits.",
    "accounts": "Invoices and documents. Can view inventory, admissions and reports.",
    "user": "All day-to-day work. Cannot manage users or integrations.",
    "auditor": "View and export everything. Cannot change anything.",
}
TENANT_ROLES = ("admin", "compliance", "warehouse", "accounts", "user", "auditor")

# (path pattern, module). First match wins. "open" = needed by every screen, available to every signed-in role.
PATHS = [
    (r"^/api/(lookups|dashboard|training)$", "open"), (r"^/training/", "open"),
    (r"^/api/admissions", "admissions"), (r"^/api/edi/mode$", "setup"), (r"^/api/(ft|edi)(/|$)", "catair"), (r"^/api/inbonds", "inbonds"),
    (r"^/api/(permits|activities)", "permits"), (r"^/api/(lots|stock|adjustments|withdrawals)", "inventory"),
    (r"^/api/documents", "documents"), (r"^/api/invoices", "invoices"), (r"^/api/(reports|recon|integrity)", "reports"),
    (r"^/api/audit", "audit"), (r"^/api/(parts|wms|erp-links|tokens)", "integration"), (r"^/api/(settings|zones|parties)", "setup"),
]
PRINT_MODULE = {"admission": "admissions", "permit": "permits", "inbond": "inbonds", "entry": "inventory", "invoice": "invoices"}
EXPORT_MODULE = {"admissions": "admissions", "admission_lines": "admissions", "lots": "inventory", "movements": "inventory", "permits": "permits",
                 "activities": "permits", "inbonds": "inbonds", "inbond_lines": "inbonds", "invoices": "invoices", "invoice_lines": "invoices",
                 "audit": "audit"}
MODULE_FEATURE = {"invoices": "invoices", "catair": "catair", "integration": "integrations"}     # modules a plan may leave out
EVERYTHING = {"admissions", "catair", "inbonds", "permits", "inventory", "documents", "invoices", "reports", "audit", "integration", "setup"}
RULES = {
    "admin": {"read": ALL, "write": ALL},
    "user": {"read": ALL, "write": ALL},
    "auditor": {"read": ALL, "write": set()},
    "compliance": {"read": {"admissions", "catair", "inbonds", "permits", "inventory", "documents", "reports", "audit"},
                   "write": {"admissions", "catair", "inbonds", "permits", "documents", "reports"}},
    "warehouse": {"read": {"admissions", "inbonds", "permits", "inventory", "documents", "reports"},
                  "write": {"inventory", "inbonds", "permits", "documents"}},
    "accounts": {"read": {"admissions", "inventory", "documents", "invoices", "reports"}, "write": {"invoices", "documents"}},
}


def module_for(path):
    m = re.match(r"^/print/(\w+)/", path)
    if m:
        return PRINT_MODULE.get(m[1])
    m = re.match(r"^/export/(\w+)", path)
    if m:
        return EXPORT_MODULE.get(m[1].removesuffix(".csv"), "audit")
    for rx, mod in PATHS:
        if re.match(rx, path):
            return mod
    return None


def can(role, module, write=False, features=None):
    """May this role use the module? `features` is the set the client's plan includes (None = not checked)."""
    if module in (None, "open"):
        return True
    rule = RULES.get(role)
    if not rule:
        return False
    allowed = rule["write" if write else "read"]
    if not (allowed == ALL or module in allowed):
        return False
    if features is not None and module in MODULE_FEATURE and MODULE_FEATURE[module] not in features:
        return False
    return True


def refusal(role, method, path, features=None, read_only_posts=()):
    """None if the request is allowed, else the sentence to send back (with the HTTP status)."""
    module = module_for(path)
    write = method not in ("GET", "HEAD") and path not in read_only_posts
    if module in MODULE_FEATURE and features is not None and MODULE_FEATURE[module] not in features:
        return 402, f"Your plan does not include this feature ({module.replace('integration', 'integrations')}). Please contact your account manager to upgrade."
    if not can(role, module, write):
        who = ROLE_LABELS.get(role, role)
        if role == "auditor":
            return 403, "this is a read-only auditor account: it can view and export records but not change them"
        return 403, f"your role ({who}) cannot {'change' if write else 'open'} this area. Ask an administrator if you need access."
    return None


def modules_for(role, features=None):
    """For the menu: which modules this role can open and which it can change."""
    read = [m for m in sorted(EVERYTHING) if can(role, m, False, features)]
    write = [m for m in sorted(EVERYTHING) if can(role, m, True, features)]
    return {"read": read, "write": write}
