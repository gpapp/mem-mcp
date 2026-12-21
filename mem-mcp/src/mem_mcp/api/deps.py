"""Request-scoped identity helpers shared by gui.py and the route modules.

`_user` answers who this request is, from verified sources only: the session
cookie, or the `request.state.user` stamp `auth_guard` writes after it checks a
credential. It deliberately never parses headers -- see its docstring.
`_require_user` turns a missing identity into a 401, `_require_admin` narrows
that to the account named in `MEM_ADMIN_USER`, and `_user_table` merges the
three credential stores into the rows the admin page shows.

This module must never import gui.py: the dependency direction is
routes_* / gui -> deps -> sessions / memory.
"""

from fastapi import Request, HTTPException

import memory as mem
from sessions import (
    list_credentials,
    list_all_google_identities,
    list_htpasswd_users,
)


def _user(request: Request) -> str:
    """The authenticated username for this request, or "anonymous".

    Deliberately does **not** parse headers. It used to end with:

        user = mem.extract_user_from_headers(dict(request.headers))
        return user

    which made every handler's `_require_user` a "did somebody hand us a
    username" check rather than an authentication check: `extract_user_from_headers`
    returns the username of an *unverified* Basic header and of four proxy
    identity headers, so any handler relying on it would serve a vault named by
    a client-supplied string. The MCP path needs that function — it is how
    `McpAuthGuard`'s verified `x-vault-user` stamp reaches the tools — but
    `/gui` and `/api/*` must not, because there is no guard on those paths that
    could have verified anything first.

    Both sources below are verified upstream: `session["user"]` by the login
    handler, `request.state.user` by `auth_guard` calling `_check_session_auth`,
    which verifies the Basic password against htpasswd and resolves a `mvk_`
    access key through the store. Keeping the verification in the middleware and
    the requirement in the handler is the point — a handler can no longer be
    reached with an identity nobody checked.
    """
    session_user = request.session.get("user")
    if session_user:
        return session_user
    return getattr(request.state, "user", "") or "anonymous"

def _require_user(request: Request) -> str:
    user = _user(request)
    if user == "anonymous" or not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return user


def _require_admin(request: Request) -> str:
    """The authenticated user, but only if they are the configured admin.

    The Service tab's operations are not per-user. A restore overwrites the
    whole vault, a reclassify rewrites every client assignment, a backup
    snapshots both collections and the graph, and an unload evicts a model
    from a GPU other users are paying a cold load for. Gating those on "whoever
    is logged in" would make them reachable by any account, so they require the
    one name in `MEM_ADMIN_USER` -- and when that is unset, by nobody.
    """
    user = _require_user(request)
    if not mem.is_admin_user(user):
        raise HTTPException(
            status_code=403,
            detail=(
                "That operation is limited to the administrator. "
                "Set MEM_ADMIN_USER to the account that may run it."
            ),
        )
    return user


def _user_table() -> list:
    """Every account, from all three stores, merged into one row per vault.

    A user is three stores, and the admin table is the only place they are
    seen together: `credentials` (registered signups), `google_identities` (a
    vault created by a first Google sign-in) and the operator's htpasswd file.
    Listing only the first is what makes a suspended user invisible next to the
    operator's own account, which is precisely the account an admin most often
    needs to find.

    The htpasswd half is read-only and says so on the row. That is not a
    rendering choice: the file is mounted `:ro` on purpose (AGENTS.md,
    "Registration"), so a Disable button over an htpasswd row would be a lie
    even if it were wired -- the password path is refused, and the htpasswd path
    still works. `can_manage` is therefore False for any account the app cannot
    fully revoke, and the UI says why.

    Never returns a password hash or a verification token. `list_credentials`
    already selects neither, and the Google query leaves out `subject` for the
    same reason: an admin table has no use for either, and a response body is
    the easiest place in the app to leak one by accident.
    """
    creds = {row["user_id"]: row for row in list_credentials()}
    google = {}
    for row in list_all_google_identities():
        google.setdefault(row["user_id"], []).append(row)
    htpasswd = set(list_htpasswd_users())

    users = []
    for name in sorted(set(creds) | set(google) | htpasswd):
        row = creds.get(name) or {}
        links = google.get(name) or []
        sources = []
        if name in creds:
            sources.append("password")
        if links:
            sources.append("google")
        if name in htpasswd:
            sources.append("htpasswd")
        created = [t for t in (
            row.get("created_at"),
            min((l["created_at"] for l in links if l.get("created_at")), default=None),
        ) if t]
        users.append({
            "user_id": name,
            "sources": sources,
            "email": row.get("email") or next(
                (l.get("email") for l in links if l.get("email")), ""),
            "verified": bool(row.get("email_verified_at")) or bool(links),
            "disabled": bool(row.get("disabled_at")),
            "created_at": min(created) if created else None,
            "is_admin": mem.is_admin_user(name),
            # Three separate reasons a row is not fully manageable, and the
            # client needs all of them, because they are three different
            # half-worked operations rather than one "no":
            #   htpasswd  -- disabling closes the password path and leaves the
            #                 htpasswd one open (the file is mounted :ro);
            #   google    -- a Google-only vault has no credentials row, so
            #                 there is no disabled_at to set and Disable is a
            #                 404, while Delete still works;
            #   nothing   -- the row came from no store the app owns.
            "can_manage": "htpasswd" not in sources and name in creds,
            "can_delete": "htpasswd" not in sources,
            "manage_note": (
                "read-only — managed in htpasswd on the host" if name in htpasswd
                else "delete only — this vault has no password to suspend"
                if name not in creds
                else ""
            ),
        })
    return users
