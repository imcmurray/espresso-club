"""Thin async client for the LNbits HTTP API.

Only the endpoints we actually use:
- POST /api/v1/account                       — create anonymous user+wallet
- PUT  /users/api/v1/user/{user_id}          — set username (admin auth)
- GET  /api/v1/wallet                         — fetch wallet balance
- POST /api/v1/payments                       — create invoice OR pay one
- GET  /api/v1/payments/{payment_hash}       — check payment status
- POST /api/v1/auth                           — admin login (gets JWT)

LNbits returns balances in millisatoshis (msat); we convert to sats at the
boundary so the rest of the app deals in whole sats.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass

import httpx

log = logging.getLogger("espresso.lnbits")


class LNbitsError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class PaymentRejected(LNbitsError):
    """The payment definitely did not happen."""


@dataclass
class PaymentStatus:
    paid: bool
    amount_sats: int | None   # signed: negative means outgoing
    payment_hash: str
    failed: bool = False   # LNbits has recorded this payment as failed


@dataclass
class WalletInfo:
    id: str
    name: str
    balance_sats: int
    admin_key: str
    invoice_key: str
    user_id: str = ""   # LNbits-side account ID, distinct from wallet id


@dataclass
class Invoice:
    payment_hash: str
    payment_request: str  # bolt11
    checking_id: str


class LNbitsClient:
    def __init__(self, base_url: str, admin_key: str, *,
                  admin_username: str | None = None,
                  admin_password: str | None = None,
                  timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.admin_key = admin_key
        # Optional super-user creds for admin-only endpoints (setting
        # usernames on accounts, etc.). Auto-discovered from the
        # /lnbits-data/admin.json file written by lnbits-init.
        self._admin_username = admin_username
        self._admin_password = admin_password
        self._admin_jwt: str | None = None
        self._client = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- admin JWT (lazy, cached) ---------------------------------------------

    async def _get_admin_jwt(self) -> str | None:
        """Login as the LNbits super-user and cache the JWT. Returns None
        if no admin creds were provided at construction time."""
        if self._admin_jwt:
            return self._admin_jwt
        if not (self._admin_username and self._admin_password):
            return None
        try:
            r = await self._client.post(
                f"{self.base_url}/api/v1/auth",
                json={"username": self._admin_username,
                       "password": self._admin_password},
            )
            if r.status_code == 200:
                self._admin_jwt = r.json().get("access_token")
                return self._admin_jwt
            log.warning("admin login failed: %d %s", r.status_code, r.text[:120])
        except httpx.HTTPError as e:
            log.warning("admin login error: %s", e)
        return None

    # -- low-level -----------------------------------------------------------

    async def _request(self, method: str, path: str, *, key: str | None = None,
                        json: dict | None = None) -> dict:
        # /api/v1/account is unauthenticated; everything else uses an X-Api-Key.
        headers = {}
        api_key = key if key is not None else self.admin_key
        if api_key:
            headers["X-Api-Key"] = api_key
        r = await self._client.request(method, f"{self.base_url}{path}",
                                        headers=headers, json=json)
        if r.status_code >= 400:
            raise LNbitsError(f"{method} {path} -> {r.status_code}: {r.text}",
                              status_code=r.status_code)
        return r.json() if r.content else {}

    # -- account / wallet creation -------------------------------------------

    async def create_user_and_wallet(self, *, user_name: str,
                                      wallet_name: str | None = None) -> WalletInfo:
        """Create a fresh LNbits user-and-wallet for one staff member.

        Uses POST /api/v1/account, which is built into LNbits v1.5+ and
        doesn't require admin auth (each call creates a new
        independently-keyed wallet).

        After the wallet is created (anonymously), we make a best-effort
        admin call to set the username on the account so the LNbits user
        list shows who's who. Failure to set the username is logged but
        not fatal — the wallet is still usable; just shows up nameless
        in the LNbits admin UI.
        """
        body = {"name": wallet_name or f"{user_name}'s tab"}
        data = await self._request("POST", "/api/v1/account", json=body)
        user_id = data.get("user", "")
        wallet = WalletInfo(
            id=data["id"],
            name=data["name"],
            balance_sats=int(data.get("balance_msat", 0)) // 1000,
            admin_key=data["adminkey"],
            invoice_key=data["inkey"],
            user_id=user_id,
        )
        return wallet

    async def _admin_get_user(self, user_id: str) -> dict | None:
        """Fetch an LNbits account by ID via the admin API. Used to
        preserve fields when doing a partial PUT update."""
        token = await self._get_admin_jwt()
        if not token:
            return None
        try:
            r = await self._client.get(
                f"{self.base_url}/users/api/v1/user/{user_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.status_code == 200:
                return r.json()
        except httpx.HTTPError as e:
            log.warning("admin_get_user error: %s", e)
        return None

    async def update_user_metadata(self, user_id: str, *,
                                    display_name: str | None = None,
                                    external_id: str | None = None) -> bool:
        """Best-effort: PUT /users/api/v1/user/{id} to set the username
        (slugified from display_name) and/or external_id (typically the
        NFC card UID). Fields left as None are preserved by fetching the
        current account first.

        LNbits's PUT validates that body.id == url.user_id and overwrites
        ALL fields with what's in the body — so we always send the full
        set, filling unspecified fields with the current values.
        """
        token = await self._get_admin_jwt()
        if not token:
            log.info("no admin JWT — skipping LNbits metadata update")
            return False

        username = (
            _slugify_for_lnbits(display_name) if display_name is not None
            else None
        )

        # If we're only updating one field, fetch the existing account so
        # we don't blank out the others.
        if username is None or external_id is None:
            current = await self._admin_get_user(user_id) or {}
            if username is None:
                username = current.get("username")
            if external_id is None:
                external_id = current.get("external_id")

        body = {"id": user_id, "username": username,
                "external_id": external_id}
        try:
            r = await self._client.put(
                f"{self.base_url}/users/api/v1/user/{user_id}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.status_code == 401:
                # JWT might have expired; re-login once and retry.
                self._admin_jwt = None
                token = await self._get_admin_jwt()
                if token:
                    r = await self._client.put(
                        f"{self.base_url}/users/api/v1/user/{user_id}",
                        json=body,
                        headers={"Authorization": f"Bearer {token}"},
                    )
            if r.status_code >= 400:
                log.warning("update LNbits user %s: %d %s",
                             user_id, r.status_code, r.text[:120])
                return False
            log.info("LNbits user %s updated: username=%s external_id=%s",
                      user_id, username, external_id)
            return True
        except httpx.HTTPError as e:
            log.warning("update_user_metadata request error: %s", e)
            return False

    # -- wallet balance / invoices / payments --------------------------------

    async def wallet_balance_sats(self, *, invoice_key: str) -> int:
        data = await self._request("GET", "/api/v1/wallet", key=invoice_key)
        return int(data["balance"]) // 1000  # msat -> sat

    async def create_invoice(self, *, invoice_key: str, amount_sats: int,
                              memo: str = "",
                              expiry: int = 3600) -> Invoice:
        """Create a Lightning invoice that expires after `expiry` seconds.

        Default 1 hour — long enough that someone can walk to their desk,
        open their Lightning wallet, and scan the QR without rush, but short
        enough that an abandoned QR won't sit around as a payment trap.
        """
        body = {"out": False, "amount": amount_sats, "memo": memo,
                "expiry": expiry}
        data = await self._request("POST", "/api/v1/payments", key=invoice_key, json=body)
        return Invoice(
            payment_hash=data["payment_hash"],
            payment_request=data["payment_request"],
            checking_id=data["checking_id"],
        )

    async def get_payment(self, *, invoice_key: str,
                          payment_hash: str) -> PaymentStatus:
        # LNbits v1.5.x returns 404 "Payment does not exist" for invoices
        # that haven't been paid yet (older versions returned {"paid": false}).
        # Treat 404 as "not paid yet" — anything else is a real error.
        try:
            data = await self._request("GET", f"/api/v1/payments/{payment_hash}",
                                        key=invoice_key)
        except LNbitsError as e:
            if e.status_code == 404:
                return PaymentStatus(paid=False, amount_sats=None,
                                     payment_hash=payment_hash)
            raise
        details = data.get("details") or {}
        msat = details.get("amount")
        amount_sats = None
        if msat is not None:
            # msat -> sat, truncating toward zero so the sign is kept.
            msat = int(msat)
            amount_sats = msat // 1000 if msat >= 0 else -(-msat // 1000)
        paid = bool(data.get("paid"))
        return PaymentStatus(
            paid=paid,
            amount_sats=amount_sats,
            payment_hash=details.get("payment_hash") or payment_hash,
            failed=not paid and details.get("status") == "failed",
        )

    async def is_invoice_paid(self, *, invoice_key: str, payment_hash: str) -> bool:
        status = await self.get_payment(invoice_key=invoice_key,
                                        payment_hash=payment_hash)
        return status.paid

    async def pay_invoice(self, *, admin_key: str, bolt11: str) -> dict:
        """Pay a bolt11 invoice.

        Raises PaymentRejected only when the payment cannot have happened:
        the request never reached LNbits, or LNbits refused it. Every other
        failure leaves the outcome unknown.
        """
        body = {"out": True, "bolt11": bolt11}
        try:
            return await self._request("POST", "/api/v1/payments",
                                       key=admin_key, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            raise PaymentRejected(f"could not reach LNbits: {e!r}") from e
        except LNbitsError as e:
            code = e.status_code
            if code is not None and 400 <= code < 500 and code != 408:
                raise PaymentRejected(str(e), status_code=code) from e
            raise

    # -- admin -------------------------------------------------------------

    async def health(self) -> bool:
        try:
            r = await self._client.get(f"{self.base_url}/api/v1/health")
            return r.status_code == 200
        except httpx.HTTPError:
            return False


def _slugify_for_lnbits(name: str) -> str:
    """Produce a username matching LNbits's ^[a-zA-Z0-9._]{2,20}$ regex.

    "Ian Test 1"     -> "Ian_Test_1_a3f4"
    "Sarah O'Brien"  -> "Sarah_OBrien_a3f4"
    "🥺 weird"       -> "weird_a3f4" (emoji stripped)
    "" or non-ASCII  -> "user_a3f4"
    """
    base = re.sub(r"[^a-zA-Z0-9]+", "_", name or "")
    base = base.strip("_.")[:14]
    if not base:
        base = "user"
    suffix = secrets.token_hex(2)  # 4 chars
    return f"{base}_{suffix}"
