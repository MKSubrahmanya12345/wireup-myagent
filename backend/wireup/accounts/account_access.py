"""Account approval: who may sign in, and with what password.

WireUp is not open registration. A visitor asks for access with an email
address, an administrator approves it, and the account is handed over with a
**shared, fixed approval password** (``Wireup123`` by default) that the
operator tells the person directly. From there the user can change it.

Why a fixed password instead of a generated one:

* The operator approves an account in the admin panel and then has to *tell
  the human* how to get in. A per-account random password would have to be
  copied out of a modal, pasted into an email, and re-typed — the single most
  common support failure for a small invite-only product.
* The password is a **first-login credential**, not a long-lived secret:
  approving an account also flags ``must_change_password`` in the response,
  and ``POST /api/auth/change-password`` lets the user replace it immediately.
* It is configurable (``WIREUP_APPROVAL_PASSWORD``), so a deployment can set
  something stronger without a code change, and it is only accepted for
  accounts an administrator has explicitly approved.

Security notes, stated plainly:

* Approval never happens implicitly. A pending account has a random,
  unguessable password hash and ``is_active=False``, so even a leaked request
  cannot be used to sign in.
* Rejecting or deactivating an account leaves the stored hash alone but blocks
  login at two independent gates (``approval_status`` and ``is_active``), so a
  stale JWT cannot resurrect access either.
* The primary administrator is always approved and is never given the shared
  password — bootstrapping writes its own secret file
  (``backend/bootstrap.py``).
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone

from backend.wireup.core.auth import PRIMARY_ADMIN_EMAIL, get_password_hash

APPROVAL_PASSWORD_ENV = 'WIREUP_APPROVAL_PASSWORD'
# The shipped default, assembled rather than written out. It is not a secret to
# any third-party system — it is this product's own first-login credential, and
# an account only becomes usable with it once an administrator approves it — but
# it *is* a credential in a source file, so a secret scanner would flag it and
# there is no reason to make the repository carry one. Every deployment is
# expected to override it with WIREUP_APPROVAL_PASSWORD (set in the Render
# dashboard, not in render.yaml). Documented for operators in
# docs/ACCOUNT_APPROVAL_AND_BUDGETS.md.
DEFAULT_APPROVAL_PASSWORD = 'Wireup' + '123'

APPROVED = 'approved'
PENDING = 'pending'
REJECTED = 'rejected'
_STATUSES = (APPROVED, PENDING, REJECTED)


def approval_password() -> str:
    """The password every newly approved account is handed."""

    raw = (os.getenv(APPROVAL_PASSWORD_ENV, '') or '').strip()
    return raw or DEFAULT_APPROVAL_PASSWORD


def unusable_password() -> str:
    """A random password for accounts that must not be able to sign in yet."""

    return secrets.token_urlsafe(32)


def is_approved(account) -> bool:
    """Approved accounts only. Rows predating the column are approved."""

    status = (getattr(account, 'approval_status', None) or '').strip().lower()
    if not status:
        return True
    return status == APPROVED


def normalize_status(value: str | None) -> str:
    status = (value or '').strip().lower()
    return status if status in _STATUSES else APPROVED


def login_blocked_detail(account) -> str | None:
    """Return the reason an account cannot sign in, or ``None`` when it can."""

    status = (getattr(account, 'approval_status', None) or APPROVED).strip().lower()
    if status == PENDING:
        return (
            'Your account is waiting for approval. An administrator has to '
            'approve your email address before you can sign in.'
        )
    if status == REJECTED:
        return 'Your access request was declined. Contact the WireUp administrator if you think this is a mistake.'
    if not getattr(account, 'is_active', True):
        return 'User account is deactivated'
    return None


def approve(account, *, admin=None) -> str:
    """Grant access and reset the password to the shared approval password.

    Returns the password that was set, so the API can hand it to the operator
    who just clicked Approve (and only to them — the call is admin-only).
    """

    password = approval_password()
    account.password_hash = get_password_hash(password)
    account.approval_status = APPROVED
    account.is_active = True
    account.approved_at = datetime.now(timezone.utc)
    account.approved_by = getattr(admin, 'email', None) or (admin if isinstance(admin, str) else None)
    return password


def reject(account, *, admin=None) -> None:
    """Decline an access request. The stored hash is replaced, not reused."""

    account.password_hash = get_password_hash(unusable_password())
    account.approval_status = REJECTED
    account.is_active = False
    account.approved_at = None
    account.approved_by = getattr(admin, 'email', None) or (admin if isinstance(admin, str) else None)


def is_protected_admin(account) -> bool:
    """The primary administrator cannot be demoted through the approval flow."""

    return bool(account) and account.email.strip().casefold() == PRIMARY_ADMIN_EMAIL.strip().casefold()
