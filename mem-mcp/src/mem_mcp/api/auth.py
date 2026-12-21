"""Credentials, the bearer ladder, the auth routes and the MCP guard.

One place decides who a request is, for every gate:

- `_verify_account` checks a password against the two credential stores;
- `resolve_bearer_token` is the whole bearer ladder;
- `_check_session_auth` turns either into the identity `/gui` and `/api/*` use;
- `McpAuthGuard` is the `/mcp` gate, which accepts an access key and nothing
  else.

`_request_path` is here because both the `/gui` middleware and the guard need
the router-relative path. The routes that sign a person in, let them in with
Google, or mint an access key live on `router`.

This module must never import gui.py: the dependency direction is
gui -> auth -> deps -> sessions / memory.
"""

import asyncio
import base64
import hmac
import logging
import os
import secrets
import subprocess
import urllib.parse
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

import google_auth
import memory as mem
import sessions as vault_sessions
from deps import _require_user
from sessions import (
    GOOGLE_PROVIDER,
    allow_registration_attempt,
    create_credentials,
    create_psk,
    delete_credentials,
    get_credentials,
    issue_verification_token,
    link_google_identity,
    list_psks,
    registration_enabled,
    resolve_google_identity,
    resolve_psk,
    revoke_psk,
    send_mail,
    user_id_taken,
    verification_email,
    verify_account_password,
    verify_email_token,
)

HTPASSWD_PATH = os.getenv("HTPASSWD_PATH", os.path.join(os.path.dirname(__file__), "..", "..", "..", "htpasswd"))


def _verify_htpasswd(username: str, password: str) -> bool:
    try:
        if not os.path.exists(HTPASSWD_PATH):
            logging.warning(f"htpasswd file not found: {HTPASSWD_PATH}")
            return False
        result = subprocess.run(
            ["htpasswd", "-vb", HTPASSWD_PATH, username, password],
            capture_output=True, text=True
        )
        result_code = result.returncode
        logging.info(f"htpasswd verify: {username} -> {result_code == 0}")
        return result_code == 0
    except Exception as e:
        logging.warning(f"htpasswd verification failed: {e}")
        return False


def _verify_account(user_id: str, password: str) -> tuple[str | None, str]:
    """The vault key this password opens, and a reason when there is one.

    Returning the key rather than a bool is the point of this function. `user_id`
    is the `userId` on every Fact, DiaryEntry and Client in the other two
    stores, so a session holding `Alice@Example.com` when the vault key is
    `alice@example.com` is a session that appears to be signed in and sees an
    empty vault. Callers must store what this returns, not what they were given.

    Two stores, checked in this order:

    1. the `credentials` table, which self-service registration writes;
    2. the operator's htpasswd file, which predates all of it.

    The order matters and is not arbitrary. An address could in principle name an
    account in both — an operator who also signs up with the same email — and
    the row this app owns is the one whose password can be rotated by the app,
    so it wins. Reversing the order would make the htpasswd copy authoritative
    and a password change made in the UI a silent no-op.

    A registered account is looked up by its exact username and then by the
    lowercased form, because a registration normalises the name it was given, so
    someone who signs up as `Alice` can sign in as `ALICE`. An htpasswd username
    is case-sensitive -- `Freddie` is a different user from `freddie` there and
    must stay one -- so the htpasswd fallback gets the string exactly as it
    arrived, which is the only way its existing accounts keep working.

    Returns `(key, reason)`, not a bare key. An account whose address has never
    been verified is refused by `verify_account_password` exactly like a wrong
    password, and "check your email" is the entire difference between a person
    who can fix the problem and one who thinks their password is broken. The
    reason travels to the login form so it can say which.

    This is the only place a password is checked. `api_login` and the `Basic`
    branch of `_check_session_auth` both come through here rather than calling
    `_verify_htpasswd` directly, because two call sites that each pick a store is
    how they end up disagreeing about who can log in.
    """
    name = str(user_id or "").strip()
    if not name or not password:
        return None, "no account name or password was given"
    for candidate in (name, name.lower()):
        try:
            record = get_credentials(candidate)
        except Exception as e:
            # A broken credentials table must not become a broken login path:
            # fall through to htpasswd so the operator can still get in to fix it.
            logging.warning(f"credential store lookup failed for {candidate!r}: {e}")
            record = None
        if record and record.get("disabled_at") is not None:
            return None, "that account has been disabled"
        if record and record.get("email_verified_at") is None:
            # Checked before the password, deliberately: telling someone their
            # password is wrong when the account simply never finished
            # registering sends them to reset a password they never got wrong.
            # This reason is only reachable for an account that exists, so it
            # discloses nothing to someone guessing names.
            return None, ("this account has not been confirmed yet — open the link "
                          "we sent to your email address")
        try:
            if verify_account_password(candidate, password):
                return candidate, ""
        except Exception as e:
            logging.warning(f"password check failed for {candidate!r}: {e}")
    if _verify_htpasswd(name, password):
        return name, ""
    return None, ""


def _signup_client(request: Request) -> str:
    """A best-effort identity for the signup rate limiter.

    The rightmost X-Forwarded-For entry, not the leftmost. nginx is configured
    with `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`, which
    *appends* the peer it saw, so the rightmost entry is the last hop that was
    not chosen by the client — a request arriving with a forged
    `X-Forwarded-For: 1.2.3.4` ends up as `1.2.3.4, <real peer>` and the real
    peer is what gets read. The leftmost entry is whatever the client sent.

    Falls back to the socket peer, which behind the proxy is nginx itself: that
    means every signup shares one bucket rather than getting a free pass, which
    is the right way for that fallback to fail.
    """
    forwarded = request.headers.get("x-forwarded-for") or ""
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    if hops:
        return hops[-1]
    client = getattr(request, "client", None)
    return getattr(client, "host", "") or "unknown"


def registration_config() -> dict:
    """Which signup methods the landing page should offer, and why not.

    Two booleans the template branches on rather than a single "registration is
    on", because the two halves fail independently. The env flag decides whether
    signup exists at all; whether it could *work* is a separate question with a
    separate answer -- SMTP for the email form, a client id and secret for
    Google. A form that renders and then returns 404 is worse than one that is
    not there, because it costs a person a page load to learn the same thing.
    """
    return {
        "email": bool(registration_enabled("email")),
        "google": bool(registration_enabled(GOOGLE_PROVIDER)),
        "password_hint": vault_sessions.MIN_PASSWORD_CHARS,
    }


def _check_session_auth(request: Request) -> str | None:
    """Returns the username if a *verified* credential is present, else None.

    This is the whole authentication decision for `/gui` and `/api/*`, so the
    password is verified rather than merely decoded. It used to be:

        decoded = base64.b64decode(auth_header.split(" ")[1]).decode("utf-8")
        if ":" in decoded:
            return decoded.split(":", 1)[0]

    which returns the username and throws the password away — so
    `Authorization: Basic base64(alice:anything)` authenticated as alice and
    reached every route on this app, including `POST /api/backup/restore/{id}`
    and `POST /api/psks`. Nothing verified it: `McpAuthGuard` verifies the same
    header, but it only wraps the MCP mount, and nginx has no `auth_basic` on
    the GUI location. The username is not a secret and the header is client
    supplied, so returning one is not authentication at all.

    Verifying costs a `htpasswd -vb` subprocess per request, which is why this
    is only reached when there is no session — a browser using the dashboard is
    on the cookie path and never pays it. Basic auth is for scripted clients.

    A stored session is evidence on its own. It used to require both `user` and
    `pass` to be present, which existed only because the Setup page needed a
    password to rebuild a Basic header from — a session whose value depends on a
    credential nobody re-supplies is a session that can be invalidated by
    anything that touches the password.
    """
    session_user = request.session.get("user")
    if session_user:
        return session_user

    auth_header = request.headers.get("Authorization") or ""
    scheme, _, rest = auth_header.partition(" ")
    scheme = scheme.lower()

    if scheme == "basic":
        try:
            decoded = base64.b64decode(rest.strip()).decode("utf-8")
        except Exception:
            return None
        # partition, not split(":", 1): a password may contain a colon, and a
        # header with no colon at all is not a Basic credential.
        name, sep, secret = decoded.partition(":")
        if not sep or not name:
            return None
        # _verify_account, not _verify_htpasswd: Basic and the login form must
        # accept exactly the same set of accounts, or a credential that works
        # in the browser is refused to a script (or worse, the reverse).
        account, reason = _verify_account(name, secret)
        if account:
            return account
        # Logged, not raised: the 401 below is the answer the client needs, and
        # a failed login attempt is worth seeing without being an exception.
        logging.getLogger("memory-vault").warning(
            f"gui: rejected Basic auth for {name!r} — password did not verify"
        )
        return None

    if scheme == "bearer":
        # resolve_bearer_token is the whole ladder, shared with McpAuthGuard, so
        # the two gates cannot drift into accepting different credentials.
        user, reason = resolve_bearer_token(rest.strip())
        if not user:
            # Logged rather than returned: this gate's 401 is a fixed JSON body
            # read by the dashboard, and the reason belongs in the log where an
            # operator looks. The MCP guard, whose 401 is read by a client with
            # no log, puts the same reason in the response instead.
            logging.getLogger("memory-vault").info(
                f"gui: rejected a bearer credential — {reason}"
            )
        return user

    return None

def resolve_bearer_token(token: str) -> tuple:
    """Resolve a presented bearer token to (user_id | None, reason).

    One ladder, used by both gates. `/mcp` and `/gui`+`/api/*` each grew their own
    bearer branch independently, and an access-key check appearing in both is
    exactly how the two start to disagree about which credentials they accept. A
    gate that accepts something the other does not is not a feature, it is a drift
    that has not happened yet.

    There was a second rung here — a Google ID token — for as long as people
    signed in to MCP by pasting a token into the Setup page. A browser sign-in no
    longer produces a bearer credential at all: the OAuth callback ends in a
    session cookie, and a cookie is not something you hand to an MCP client. So
    the ladder is one rung deep again and an access key is the only thing it
    accepts. Google is still how a person gets in; it just is not what they
    present afterwards.

    Returns the username, never a role: `userId` in this app *is* the username, so
    resolving a credential and choosing a vault are the same statement.
    """
    # str(), not just strip(): this is called from a middleware, so anything
    # that can reach it must come back as a refusal rather than a traceback.
    token = str(token or "").strip()
    if not token:
        return None, "no token was presented"

    record = resolve_psk(token)
    if record:
        return record["user_id"], ""

    return None, "that is not a known credential"


def _request_path(request) -> str:
    """The path the router matched, without the deployment's path prefix.

    `Request.url.path` is `root_path + path`, and this app sets root_path from
    `BASE_URL`'s path -- `/mem-mcp` in the documented deployment. The gate below
    compares *router-relative* prefixes (`/gui`, `/api`), so against
    `/mem-mcp/api/...` both tests were false and the middleware answered by
    doing nothing at all: every `/api/*` route was reachable with no credential
    as far as this gate was concerned, and the only check left was the handler's
    own `_require_user`. Nothing logged the difference.

    `scope["path"]` is the value the router sees, and uvicorn sets it to the full
    request path -- Starlette's router is what strips root_path -- so it may
    arrive with or without the prefix depending on the server. Both are handled.
    """
    scope = getattr(request, "scope", None) or {}
    root = str(scope.get("root_path") or "").rstrip("/")
    path = scope.get("path") or ""
    if not path:
        path = getattr(getattr(request, "url", None), "path", "") or ""
    if root and (path == root or path.startswith(root + "/")):
        path = path[len(root):] or "/"
    return path


# The 503 helper is here because api_register raises through it and this module
# may not import gui.py. gui.py imports it back for its own routes; _conflict,
# the 409 sibling, lives in routes_clients.py with the routes that raise it.
def _service_unavailable(exc: Exception) -> HTTPException:
    """Log a RuntimeError that is about to become a 503, and build the response.

    The detail string is the only thing that says *why* — "Another maintenance
    operation is running" and "Ollama timed out" are completely different
    problems for whoever reads the log, and both used to be discarded on the way
    out of the handler. A 503 in the access log with no reason anywhere else is
    indistinguishable from the service being down, which is how a reclassify
    timeout came to be read as an out-of-memory crash.
    """
    logging.getLogger("memory-vault").error(
        f"api 503: {type(exc).__name__}: {exc}", exc_info=exc
    )
    return HTTPException(status_code=503, detail=str(exc))


# ---------------------------------------------------------------------------
# Auth, registration, Google sign-in and access-key routes
# ---------------------------------------------------------------------------
router = APIRouter()


class LoginRequest(BaseModel):
    # Called `username` on the wire because that is what the form has always sent
    # and what an htpasswd operator types. A registered account's key is the
    # username they chose, and an operator's is the name in their htpasswd file --
    # so one field covers both, and _verify_account decides which store answers.
    username: str
    password: str


@router.post("/api/auth/login", response_class=JSONResponse)
async def api_login(request: Request, body: LoginRequest):
    account, reason = _verify_account(body.username, body.password)
    if account:
        # clear() first, so the middleware deletes the old row and mints a new
        # session id rather than upgrading whatever id was already in the
        # browser. The password is verified here and then dropped on the floor:
        # it used to be written to the session so the Setup page could echo it,
        # and sessions are now persisted to disk.
        request.session.clear()
        # `account`, not body.username: _verify_account returns the vault key that
        # actually verified, and storing what was typed would sign someone into a
        # vault that does not exist -- a session that looks signed in and reads
        # as empty. See _verify_account.
        request.session["user"] = account
        return {"status": "ok", "user": account}
    # 403, not 401, when we know who they are and the problem is the account
    # rather than the password: a browser should not be told to retry the same
    # credentials. Only the "unverified" case ever reaches here with a real
    # account behind it, and telling that person their password is wrong sends
    # them to reset a password they never got wrong.
    raise HTTPException(status_code=403 if reason else 401, detail=reason or "Invalid credentials")


@router.post("/api/auth/logout", response_class=JSONResponse)
async def api_logout(request: Request):
    request.session.clear()
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Self-service registration and Google sign-in
#
# Both methods are opt-in, and both are GUI-only. "GUI-only" is not a restriction
# imposed here for tidiness -- it is what falls out of the design. A signup
# produces a vault key, and a vault key is a credential, so exposing it on /mcp
# would mean an unauthenticated endpoint on the path that holds every MCP tool.
# The MCP side is unchanged and remains token-only: an account that exists gets
# its access key from Setup -> Access Keys like any other.
#
# Every route here lives under /api/auth/, which is the *only* prefix auth_guard
# lets through unauthenticated, so they are open by construction. That is what a
# signup endpoint has to be, and it is also why the flag defaults off.
#
# Sign-in and sign-up are deliberately not the same route. `registration_enabled`
# gates *creating* an account; signing in with an account that already exists must
# keep working after an operator turns registration off, or switching the flag
# would lock out every Google user who ever signed up. `GET /api/auth/google/start`
# is therefore gated on the client being configured and nothing else, and the
# refusal for an unknown account lives in the callback where the two can be told
# apart.
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    username: str = ""
    email: str = ""
    password: str = ""


def _require_registration(method: str, request: Request) -> None:
    """Refuse a signup attempt, or return. See AGENTS.md "Registration" for the order.

    The throttle runs *before* the flag check, deliberately. Counting only
    successful attempts would mean an operator who turned registration off had also
    removed the rate limit from a route that is still mounted, and that the
    counter only ever saw people who got in -- which is not what an attacker does.
    """
    if not allow_registration_attempt(_signup_client(request)):
        raise HTTPException(
            status_code=429,
            detail="Too many signup attempts. Try again in a few minutes.",
        )
    if not registration_enabled(method):
        # 404, not 403. A disabled signup route should be indistinguishable from
        # one that was never mounted, so turning the flag off does not advertise
        # the feature to someone probing for it.
        raise HTTPException(status_code=404, detail="Not found")


def _base_url() -> str:
    return (mem.BASE_URL or "").rstrip("/")


def _landing(**params) -> str:
    """Back to the front door with a message in the query string.

    Every outcome of both flows ends here rather than rendering something of its
    own, so there is one place that knows what the page says and one redirect to
    follow. The values are fixed strings chosen in this file; nothing
    request-controlled reaches the URL.
    """
    query = urllib.parse.urlencode(params)
    return f"{_base_url()}/" + (f"?{query}" if query else "")


@router.post("/api/auth/register", response_class=JSONResponse, status_code=201)
async def api_register(request: Request, body: RegisterRequest):
    """Create an account and send its verification message. Does not sign in.

    Not signing in is the point rather than an omission: the address has not been
    proven, so a session handed out here would be a session for an account nobody
    can use yet and nobody else can reach. The response tells the client to show
    "check your mail", and the account becomes usable the moment the link is
    followed.
    """
    _require_registration("email", request)
    try:
        record = create_credentials(body.username, body.password, body.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    token = issue_verification_token(record["user_id"])
    verify_link = f"{_base_url()}/api/auth/verify?token={urllib.parse.quote(token)}"
    subject, text = verification_email(record["user_id"], verify_link)
    try:
        # to_thread: smtplib blocks, and this is an async route. A relay that
        # accepts the connection and then never speaks would otherwise hold the
        # whole event loop for the SMTP timeout.
        await asyncio.to_thread(send_mail, record["email"], subject, text)
    except Exception as exc:
        # Undo the row. A half-made account that can never be verified and whose
        # name the person cannot reclaim is worse than no account: the username is
        # now taken by something that will never work, and a second attempt says
        # "that username is taken".
        delete_credentials(record["user_id"])
        logging.getLogger("memory-vault").error(
            f"signup: could not send verification mail for {record['user_id']!r}: "
            f"{type(exc).__name__}: {exc}", exc_info=exc,
        )
        raise _service_unavailable(
            RuntimeError("the account was not created because the confirmation "
                         "email could not be sent — nothing was saved, try again")
        )

    logging.getLogger("memory-vault").info(
        f"signup: account {record['user_id']!r} created, verification sent"
    )
    return {
        "status": "ok",
        "user": record["user_id"],
        "email": record["email"],
        "verification_sent": True,
    }


@router.get("/api/auth/verify", response_class=JSONResponse)
async def api_verify_email(request: Request, token: str = ""):
    """Spend a verification token. The token is the credential; no session needed.

    A GET rather than a POST because the link comes out of a mail client, and a
    mail client will not POST. That also means the URL carries a live credential in
    a browser history and possibly a proxy log, which is why the token is
    single-use and why it is stored only as a hash.
    """
    user_id = verify_email_token(token)
    if user_id:
        logging.getLogger("memory-vault").info(f"signup: verified {user_id!r}")
    else:
        # One answer for a bad token, an already-spent one and an empty one. The
        # distinguishing cases are not useful to whoever holds the link, and a
        # message saying "this token was already used" tells an attacker the
        # difference between a live guess and a dead one.
        logging.getLogger("memory-vault").info("signup: a verification link was not usable")
    return RedirectResponse(url=_landing(verified="1" if user_id else "0"), status_code=302)


@router.get("/api/auth/google/start")
async def api_google_start(request: Request):
    """Redirect to Google's consent screen.

    Gated on the client being configured, and *not* on the registration flag --
    see the section comment. Switching registration off has to stop new accounts
    without signing out the people who already have one.
    """
    if not google_auth.configured():
        raise HTTPException(status_code=404, detail="Not found")
    state = secrets.token_urlsafe(24)
    # In the server-side session, not a cookie of our own: it is already writable,
    # it is HttpOnly, and it is cleared on the same request that consumes it.
    request.session["oauth_state"] = state
    url = google_auth.authorization_url(state, google_auth.callback_url(_base_url()))
    return RedirectResponse(url=url, status_code=302)


@router.get("/api/auth/google/callback")
async def api_google_callback(request: Request, code: str = "", state: str = "",
                              error: str = "", error_description: str = ""):
    """Finish a Google sign-in and create the account on first use.

    The `state` check is the CSRF defence for the whole flow: without it, a code
    minted for someone else's login could be posted here and signed in as them.
    It is compared with `compare_digest` and consumed either way, so a state can
    be replayed exactly once.
    """
    expected = str(request.session.get("oauth_state") or "")
    request.session["oauth_state"] = ""
    if not expected or not state or not hmac.compare_digest(str(state), expected):
        logging.getLogger("memory-vault").info("google sign-in: state did not match")
        return RedirectResponse(url=_landing(google="state"), status_code=302)

    if error or not code:
        # Google refused, or the person dismissed the consent screen. Both are
        # normal outcomes, not failures to log loudly.
        return RedirectResponse(url=_landing(google="declined"), status_code=302)

    logger = logging.getLogger("memory-vault")
    try:
        redirect_uri = google_auth.callback_url(_base_url())
        access_token = await asyncio.to_thread(google_auth.exchange_code, code, redirect_uri)
        info = await asyncio.to_thread(google_auth.fetch_userinfo, access_token)
    except google_auth.GoogleOAuthError as exc:
        # The exception's own text is free of code and token material and is the
        # one line an operator needs to tell "the code expired" from "Google is
        # unreachable".
        logger.warning(f"google sign-in: {exc}")
        return RedirectResponse(url=_landing(google="failed"), status_code=302)

    subject = info["subject"]
    link = resolve_google_identity(subject, GOOGLE_PROVIDER)
    if link:
        user_id = link["user_id"]
    else:
        user_id = _google_signup(info, logger)
        if not user_id:
            return RedirectResponse(url=_landing(google="closed"), status_code=302)

    request.session.clear()
    request.session["user"] = user_id
    logger.info(f"google sign-in: user={user_id}")
    return RedirectResponse(url=f"{_base_url()}/gui", status_code=302)


def _google_signup(info: dict, logger) -> str | None:
    """First-time Google sign-in: create the vault, or say why not.

    Returns the new vault key, or None having already redirected nothing --
    the caller turns None into one "closed" outcome, which is what the person
    sees. Each refusal is a different problem and the caller is the only place
    that knows which, so they are logged here and answered there.

    The vault key is the *address*, and there is no verification mail for it,
    which is the whole justification: Google has already verified that this
    account controls this address, so re-verifying it would prove nothing and cost
    a message that could not be delivered anyway.
    """
    address = info["email"]
    if not address or not info["email_verified"]:
        # Google says it will only return an email for a verified address, so an
        # unverified or empty one means the scope was not granted or the account
        # has no address. Either way there is no vault key to build from.
        logger.info("google sign-in: no verified email address, refusing to create an account")
        return None
    if not registration_enabled(GOOGLE_PROVIDER):
        logger.info("google sign-in: unknown account and registration is closed")
        return None
    if user_id_taken(address):
        # An account under this name already exists, so the right answer is to sign
        # in with its password rather than to open a second way into the same
        # vault. Google has proved who the person is; it has not proved which of
        # their accounts they meant, and a subject link is the only thing that can.
        logger.info(
            f"google sign-in: {address!r} is already a vault; not opening a second "
            "way in -- sign in with that account's username and password"
        )
        return None
    link_google_identity(info["subject"], address, email=address, name=info["name"])
    logger.info(f"signup: google account created vault {address!r}")
    return address


@router.get("/api/whoami", response_class=JSONResponse)
async def api_whoami(request: Request):
    return {"user": _require_user(request)}


# ---------------------------------------------------------------------------
# Access keys (MCP pre-shared keys)
#
# A PSK is the credential an MCP client presents as `Authorization: Bearer
# mvk_…`. It is minted here, shown exactly once, and revocable here — which is
# the whole reason the app validates it rather than nginx: a key an operator
# can take away without editing a file on the host is a key that gets taken
# away when a laptop goes missing.
#
# Every handler is scoped to the caller's own userId, in the query itself
# (revoke_psk) rather than by reading a row and comparing in Python. Do not
# "simplify" that into a fetch-then-check: it is a fetch-then-check that made
# ownership a TOCTOU window.
# ---------------------------------------------------------------------------

class PskCreateRequest(BaseModel):
    label: str = ""
    expiresInDays: Optional[int] = None


@router.get("/api/psks", response_class=JSONResponse)
async def api_list_psks(request: Request):
    """The caller's own keys, and how many browsers hold a live session."""
    user_id = _require_user(request)
    return {
        "psks": list_psks(user_id),
        "sessions": vault_sessions.active_sessions_for_user(user_id),
    }


@router.post("/api/psks", response_class=JSONResponse)
async def api_create_psk(request: Request, body: PskCreateRequest):
    """Mint a key. The plaintext is in this response and nowhere else, ever.

    A 201 because a key was created and this cannot be repeated: calling this
    twice does not return the first key, it mints a second one. The UI treats
    the response as single-use and says so.
    """
    user_id = _require_user(request)
    try:
        created = create_psk(user_id, label=body.label, expires_in_days=body.expiresInDays)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # The id, the owner and the key; never the digest, and never the plaintext
    # again. An admin action is worth an INFO line — it is not a failure.
    logging.getLogger("memory-vault").info(
        f"psk created: id={created['id'][:8]} user={user_id} label={created['label']!r}"
    )
    return created


@router.delete("/api/psks/{psk_id}", response_class=JSONResponse)
async def api_revoke_psk(psk_id: str, request: Request):
    """Revoke a key immediately. 404 for unknown, not yours, or already revoked."""
    user_id = _require_user(request)
    if not revoke_psk(psk_id, user_id):
        # One answer for all three, so the endpoint cannot be walked to discover
        # which key ids exist.
        raise HTTPException(status_code=404, detail="No such access key")
    logging.getLogger("memory-vault").info(
        f"psk revoked: id={psk_id[:8]} user={user_id}"
    )
    return {"ok": True, "id": psk_id}


# ---------------------------------------------------------------------------
# MCP authentication
# ---------------------------------------------------------------------------

class McpAuthGuard:
    """Authenticates a request to the MCP app and records who it belongs to.

    Exactly one credential is accepted: `Authorization: Bearer mvk_…`, a
    pre-shared key from Setup → Access Keys. Nothing else.

    Two credentials that used to be accepted here are deliberately not, and
    both removals are the point rather than a simplification:

      * a **session cookie**. A cookie is a *bearer* credential that the
        browser sends on its own. Handing the same credential to an MCP client
        means anything that can reach the MCP endpoint can replay it, and it
        cannot be scoped to one device — the opposite of what an access key is
        for. The dashboard keeps its sessions; `/gui` and `/api/*` are gated by
        `auth_guard` instead, which is where a cookie belongs.
      * **`Authorization: Basic`**, previously verified against the app's
        htpasswd. It is per-call and stateless, so the objection to it is not
        the mechanism but the credential: it is the account password, so every
        client holds a credential that unlocks `/api/*` as well, that rotates
        only when a human changes it, and that cannot be revoked for one lost
        laptop without changing it for everyone.

    On success the verified user is stamped into the scope as X-Vault-User,
    which VaultSessionMiddleware has already stripped from the request, so
    downstream code reads an identity nobody could have sent itself. Anything
    else is a 401: with no credential the tools used to run as the user
    "anonymous" and return somebody else's (empty) vault rather than an
    error, which reads like a successful empty search.
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _unauthenticated(reason: str) -> bytes:
        import json as _json
        return _json.dumps({"error": "unauthorized", "detail": reason}).encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = [(k.lower(), v) for k, v in scope["headers"]]
        user = None

        authorization = ""
        for key, value in headers:
            if key == b"authorization":
                authorization = value.decode("latin-1", "replace")
                break

        # Bearer only. split, not [1] on a fixed index: a bare
        # "Authorization: Bearer" with no token raised IndexError and turned a
        # bad request into a 500, which tells the client nothing and reads as a
        # server fault. resolve_bearer_token owns the whole ladder and is shared
        # with the /gui gate.
        reason = "no credential was presented"
        if authorization.lower().startswith("bearer "):
            parts = authorization.split(None, 1)
            if len(parts) == 2:
                user, reason = resolve_bearer_token(parts[1])

        if user is None:
            logging.getLogger("memory-vault").warning(
                "mcp: unauthenticated request to %s — %s",
                scope.get("path"), reason,
            )
            body = self._unauthenticated(
                "MCP accepts an access key. Send 'Authorization: Bearer "
                f"mvk_…' -- create one in Setup → Access Keys. {reason}. "
                "A session cookie, Basic auth and a Google sign-in are not "
                "accepted here: a browser sign-in ends in a session cookie, "
                "and a cookie is not an MCP credential."
            )
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="Architectural Tool Vault"'),
            ]})
            await send({"type": "http.response.body", "body": body})
            return

        scope["headers"] = [(k, v) for k, v in scope["headers"]
                            if k.lower() != vault_sessions.VAULT_USER_HEADER]
        scope["headers"].append((vault_sessions.VAULT_USER_HEADER, user.encode("utf-8")))
        await self.app(scope, receive, send)
