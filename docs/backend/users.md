# Authentication

Authentication uses Ed25519-signed JWTs. The token can be passed as a `Bearer` header or an `auth_token` HttpOnly cookie (set by the `/token` endpoint).

## Auth flow

1. `POST /token` — validates credentials and sets an HttpOnly cookie in addition to returning the token in the response body.
2. All protected routes declare a `get_current_active_user` dependency.
3. Admin routes additionally declare a `get_current_admin` dependency, which checks `UserAuth.role == "admin"`.

## Login hardening

- **Constant-time credential check.** `is_valid_credentials` always runs a bcrypt verification — against a fixed dummy hash when the account is missing or disabled — so a failed login costs the same whether or not the email is registered, closing the user-enumeration timing oracle.
- **Rate limiting.** `/token` and `/change-password` are throttled per client IP via `slowapi` (defaults `login_rate_limit` / `change_password_rate_limit` = `10/minute`, configurable in the `[authentication]` config table). The shared `Limiter` lives in `ahbackend.users.users` and is attached to `app.state` in `api.py`.
- **Password policy.** `change_password` rejects a new password that is unchanged, shorter than 8 characters, or over bcrypt's 72-byte limit (guarding its silent truncation) via `validate_password_policy`.

::: ahbackend.users.users
    options:
      filters:
        - "!^router$"
        - "!^pwd_context$"
