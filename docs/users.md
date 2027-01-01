# Users and sign-in

- [Email sign-in codes](#email-sign-in-codes)
- [Invite a user](#invite-a-user)
- [Roles and permissions](#roles-and-permissions)
- [Manage users from the host](#manage-users-from-the-host)
- [Limits and sessions](#limits-and-sessions)

The first admin is created from the configuration on the first start. See
[Secrets](setup.md#secrets).

## Email sign-in codes

With the example configuration, signing in is a password followed by a 6-digit
code emailed to the user. That needs a working mail server and an address for the
first admin:

```toml
[server]
public_url = "https://factory.example.com"   # used for the sign-in link in invitations
admin_email = "you@example.com"              # where the first admin gets codes (or FACTORY_ADMIN_EMAIL)

[email]
kind = "smtp"
host = "smtp.example.com"
port = 587                                   # STARTTLS; port 465 uses implicit TLS
username = "factory"
from_addr = "factory@example.com"
```

Put the SMTP password in `FACTORY_SMTP_PASSWORD`, never in the file.

| `[auth] two_factor` | Signing in takes |
|---|---|
| `"email"` | Password, then an emailed code. `factory serve` refuses to start without `[email]` |
| `"off"` | Password only |
| not set | A code exactly when `[email]` is configured, so an install without a mailer still starts (password only, with a warning) |

For development, `[email] kind = "outbox"` writes messages to `data/outbox/`
instead of sending them. The files hold codes and temporary passwords in
plaintext.

Email codes protect against a guessed or leaked password, not against a
compromised mailbox.

## Invite a user

Invitations need `[email]` and `[server] public_url`.

1. Go to **Users**.
2. Pick a username, an email address and a role.
3. Press **Create and email invite**.

The factory generates a temporary password and emails it to the user with a
sign-in link. The admin never sees it. The user signs in, enters the emailed code
if codes are on, and must choose their own password before doing anything else.

The temporary password expires after `[auth] temp_password_hours` (default 72).
Use **Resend invite** to issue a new one. For a user who has already signed in,
the same button is **Reset password**.

Everyone can change their own password under **account**. A password must have at
least `[auth] min_password_length` characters (default 12).

The **Audit** page records sign-ins and every user change. It never records
passwords or codes.

## Roles and permissions

| Permission | viewer | contributor | reviewer | operator | admin |
|---|:---:|:---:|:---:|:---:|:---:|
| Read issues, runs and costs | ✅ | ✅ | ✅ | ✅ | ✅ |
| `issues.create`: propose issues and comment | | ✅ | ✅ | ✅ | ✅ |
| `feedback.manage`: add and dismiss agent feedback | | ✅ | ✅ | ✅ | ✅ |
| `issues.triage`: accept or reject issues, answer questions (gate 1) | | | ✅ | ✅ | ✅ |
| `review.merge`: merge, request changes, reject in review (gate 2) | | | ✅ | ✅ | ✅ |
| `controls.manage`: pause the factory, stop runs, change budgets | | | | ✅ | ✅ |
| `deploy.restart`: restart the factory | | | | ✅ | ✅ |
| `users.manage`: manage users and permissions | | | | | ✅ |

Admins can also give a user a custom set of permissions. At least one enabled
user must keep `users.manage`.

## Manage users from the host

Anyone who can run commands on the host can administer users without signing in.
This is the way back in if you are locked out. Replace `alice` with the user's
name.

```bash
factory user list
```

```bash
factory user set-password alice   # prompts; no email needed
```

```bash
factory user set-email alice --email alice@example.com
```

```bash
factory user invite alice   # emails a new temporary password
```

```bash
factory user create alice --email alice@example.com --role admin   # emails an invitation
```

```bash
factory user set-role alice --role reviewer
```

```bash
factory user disable alice   # and `enable` to undo
```

## Limits and sessions

- A sign-in code stays valid for `[auth] code_ttl_minutes` (default 10), works
  once and allows 5 tries.
- A new code can be requested once a minute, and a user is sent at most 5 codes
  an hour.
- Failed sign-ins are limited to 5 in 5 minutes, per IP address and per user.
- A session lasts 12 hours. Disabling a user, or changing their password or email
  address, ends their sessions.
