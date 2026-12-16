import logging
from typing import Optional

import requests
from requests.cookies import merge_cookies
from requests.utils import cookiejar_from_dict

from uwazi_api.adapters.login_session_cache import cached_login_session, remember_login_session
from uwazi_api.adapters.request_retry import requests_login_session, requests_retry_session
from uwazi_api.domain.credentials import require_credentials
from uwazi_api.domain.exceptions import (
    AuthenticationError,
    CredentialsRejectedError,
    TwoFactorRequiredError,
    TwoFactorTokenInvalidError,
)
from uwazi_api.instance_urls import first_instance_url
from uwazi_api.iso_639_choices import iso_639_choices
from uwazi_api.ports.http_port import HttpClientPort


class HttpClientAdapter(HttpClientPort):
    def __init__(
        self,
        url: str,
        user: Optional[str] = None,
        password: Optional[str] = None,
        token: Optional[str] = None,
        use_cached_session: bool = True,
    ):
        if not url:
            raise ValueError("URL is required and cannot be None or empty")
        # ``UWAZI_URL`` may hold a comma-separated list of instances. This
        # adapter speaks to ONE, so a list resolves to the first configured URL
        # (the repo-wide single-instance convention) instead of being glued
        # into a URL like ``http://a,https://b/api/login`` — which ``requests``
        # rejects with ``InvalidURL``.
        url = first_instance_url(url) or ""
        if not url:
            raise ValueError("URL is required and cannot be None or empty")
        url = url.rstrip("/")
        for language in iso_639_choices:
            if url[-3:] == f"/{language[0]}":
                url = url[:-3]
        self.url = url
        # A login is attempted ONLY with both credentials present. An empty
        # username or password raises instead of being sent to the instance, so
        # no default account is ever assumed and no empty login is tried.
        # A client built with NEITHER credential stays unauthenticated: the
        # documented public-client case, where reads work and writes answer
        # 401. An EXPLICITLY empty credential is a mistake and raises.
        if user is not None or password is not None:
            user, password = require_credentials(user, password)
        self.user = user
        self.password = password
        self.token = token
        self.request_adapter = requests_retry_session()
        # A NO-RETRY twin of the retry session: same timeout guarantee, but a
        # 4xx/5xx answers in one round trip. Callers opt in per request via
        # ``post_json(..., retries=False)`` — the bulk ``multipleupdate`` call
        # uses it, because its refusal is DETERMINISTIC (a payload Uwazi's
        # validator crashes on) and callers fall back per entity anyway: with
        # the maintenance-grade retry package (10 retries, backoff up to 120 s)
        # a bad payload stalled the caller for ~10 minutes of silent retries.
        self.fast_adapter = requests_retry_session(retries=0)
        # The no-retry twin must authenticate exactly like the main session.
        # Login/cached `connect.sid` cookies live in `request_adapter.cookies`,
        # so leaving the twin with its own empty jar made every `retries=False`
        # call (the bulk `multipleupdate` write) answer 401 Unauthorized.
        self.fast_adapter.cookies = self.request_adapter.cookies
        self.headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/json",
        }
        self.graylog = logging.getLogger("graylog")
        self.use_cached_session = use_cached_session
        self.connect_sid = self._resolve_connect_sid() if user and password else None

    def _resolve_connect_sid(self) -> str:
        if self.use_cached_session:
            cached = cached_login_session(self.url, self.user, self.password)
            if cached:
                # Same wire effect as the jar merge in _get_connect_sid: a
                # domainless hostOnly cookie is sent to this adapter's URL
                # (see tests/test_login_cookie_carryover.py for the domain trap).
                self.request_adapter.cookies.update(cookiejar_from_dict({"connect.sid": cached}))
                self.graylog.info(f"Reusing the cached Uwazi session for {self.url}")
                return cached
        sid = self._get_connect_sid()
        remember_login_session(self.url, self.user, self.password, sid)
        return sid

    def post_multipart(
        self,
        url: str,
        data: Optional[dict] = None,
        files: Optional[list] = None,
        cookies: Optional[dict] = None,
    ):
        """Send a multipart/form-data POST request.

        Strips ``Content-Type`` from the default headers so ``requests``
        can set the correct ``multipart/form-data; boundary=...`` header.
        """
        headers = {k: v for k, v in self.headers.items() if k != "Content-Type"}
        return self.request_adapter.post(
            url,
            headers=headers,
            data=data,
            files=files,
            cookies=cookies,
        )

    def post_json(
        self,
        url: str,
        json: dict,
        cookies: Optional[dict] = None,
        retries: bool = True,
    ):
        """Send a JSON POST request.

        Sends the payload as ``application/json`` using the default headers.
        ``retries=False`` answers the FIRST refused status instead of riding
        the maintenance-retry backoff — for callers that fall back per entity
        on a refusal (the bulk ``multipleupdate`` write), whose retry storm
        only delayed the per-entity attribution by minutes.
        """
        session = self.request_adapter if retries else self.fast_adapter
        return session.post(
            url,
            headers=self.headers,
            json=json,
            cookies=cookies,
        )

    def _get_connect_sid(self) -> str:
        # Login is a handshake, not a maintenance-window call: use a session
        # WITHOUT the exponential-backoff status-retry policy. That policy (up to
        # ~10 minutes of sleeps) exists to ride out 502s on API calls; on login
        # it only turns a wrong scheme/URL into a multi-minute stall of whatever
        # thread is logging in. Scheme fallback lives in the agent's
        # ``login_url_candidates``, so a failed attempt here must fail fast.
        #
        # It still gets LOGIN_TIMEOUT and a couple of TRANSPORT retries: login is
        # the one call every operation depends on, and a remote instance that is
        # merely slow to answer it (TLS handshake, a busy box, a 30s+ auth hash)
        # must not fail the whole run. Status retries stay 0 so a wrong URL or
        # bad credentials still fail immediately.
        login_session = requests_login_session()
        try:
            try:
                response = login_session.post(
                    f"{self.url}/api/login",
                    headers=self.headers,
                    json={"username": self.user, "password": self.password, **({"token": self.token} if self.token else {})},
                )
            except requests.exceptions.RequestException as exc:
                # A transport failure here is UNActionable as a raw urllib3
                # string ("Max retries exceeded ... Read timed out"); name the
                # instance, the cause, and what to check so whoever reads the
                # failure — terminal, toast or error dialog — knows the next step.
                self.graylog.error(f"Login into {self.url} failed: {exc}")
                raise AuthenticationError(
                    f"cannot reach the Uwazi instance at {self.url} ({type(exc).__name__}: {exc}). "
                    f"Check that the URL is correct and reachable from this service, and that it serves HTTPS."
                ) from exc
            if response.status_code != 200:
                if response.status_code in (401, 403):
                    # The instance ANSWERED and refused the credentials: a wrong
                    # password or account. The web login gate counts only this
                    # case towards its failed-login lockout.
                    raise CredentialsRejectedError(response.status_code)
                # ``/api/login`` produces a 400 only for ``TwoFactorTokenInvalid``
                # (a malformed body is a 422), so the status alone identifies the
                # two 2FA answers: 409 = a code is required, 400 = the code was
                # wrong or expired.
                if response.status_code == 409:
                    raise TwoFactorRequiredError()
                if response.status_code == 400:
                    raise TwoFactorTokenInvalidError()
                raise AuthenticationError(f"Login failed: {response.status_code}")
            cookie = response.cookies.get("connect.sid")
            if not cookie:
                raise AuthenticationError("No connect.sid cookie received")
            # Carry the SERVER-parsed cookies over as-is. Re-building the
            # session cookie with ``cookies.set(domain=hostname)`` marks it
            # ``domain_specified``, and http.cookiejar then never sends it to a
            # bare host such as localhost (the domain would have to end in
            # ".localhost"). The session would silently stop authenticating:
            # Uwazi's reads are public, so only the first write reveals it —
            # a 401 on every entity create/update.
            merge_cookies(self.request_adapter.cookies, login_session.cookies)
        finally:
            login_session.close()
        self.graylog.info(f"Login into {self.url}: {response.status_code}")
        return cookie
