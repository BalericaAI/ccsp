# Registering OpenVAS in Microsoft Entra ID

**Goal:** make the OpenVAS MCP endpoint an **identity object in Microsoft Entra ID**
(formerly Azure AD) that *requires permissions* — i.e. only users your tenant admin
has granted access may use it, the app's API access is explicitly consented, and
roles (operator vs viewer) are governed by Entra, not by a shared secret.

This walks the **full app-registration lifecycle**: register → require API
permissions + admin consent → define app roles → require user assignment → secure
the endpoint → (optionally) give OpenVAS its own service identity to call APIs.

> Portal and CLI (`az`) steps are both shown. The CLI assumes
> `az login` and an admin role (Application Administrator / Cloud Application
> Administrator, and a Privileged Role Admin or Global Admin to grant admin consent).

---

## 0. The two object types (read this first)

Entra ID splits every app into **two** objects — this trips everyone up:

| Object | Also called | Scope | Holds |
|---|---|---|---|
| **Application** | "App registration" | One, in your home tenant | Identity config: redirect URIs, exposed scopes, app roles, requested API permissions, credentials |
| **Service principal** | "Enterprise application" | One **per tenant** that uses the app | The *instance*: user/group assignments, admin-consented grants, "assignment required" toggle, Conditional Access |

"Add OpenVAS as an object **requiring permissions**" touches both: the **app
registration** *requests* permissions; the **service principal** is where those
grants are **consented** and where you require users to be assigned.

---

## 1. Register OpenVAS as an application

**Portal:** Entra admin center → *Applications → App registrations → New registration*.
- Name: `OpenVAS Scanner`.
- Supported account types: *Single tenant* (this org only) for a class.
- Redirect URI (needed only for interactive sign-in — see §5): type *Web*,
  value `https://openvas-mcp.balerica-ai.org/oauth2/idpresponse`
  (the AWS ALB's OIDC callback path; adjust to your endpoint).
- Register.

**CLI:**
```bash
az ad app create \
  --display-name "OpenVAS Scanner" \
  --sign-in-audience AzureADMyOrg \
  --web-redirect-uris "https://openvas-mcp.balerica-ai.org/oauth2/idpresponse"
APP_ID=$(az ad app list --display-name "OpenVAS Scanner" --query "[0].appId" -o tsv)

# Create the service principal (the Enterprise App instance) for this app:
az ad sp create --id "$APP_ID"
```
Note the **Application (client) ID** (`$APP_ID`) and your **Directory (tenant) ID**.

---

## 2. Require API permissions + admin consent (the "requires permissions" core)

Entra distinguishes:
- **Delegated** permissions — the app acts *on behalf of the signed-in user*
  (e.g. `User.Read`). Some require admin consent, some don't.
- **Application** permissions — the app acts *as itself*, no user (e.g.
  `User.Read.All`). **Always require admin consent.**

Add, for example, delegated `User.Read` (sign-in + read the user's profile) and —
if OpenVAS will call Graph as itself (see §6) — application `User.Read.All`.

**CLI** (Microsoft Graph's well-known app id is `00000003-0000-0000-c000-000000000000`):
```bash
GRAPH=00000003-0000-0000-c000-000000000000
# Delegated User.Read:
az ad app permission add --id "$APP_ID" --api $GRAPH \
  --api-permissions e1fe6dd8-ba31-4d61-89e7-88639da4683d=Scope
# Application User.Read.All (app-only):
az ad app permission add --id "$APP_ID" --api $GRAPH \
  --api-permissions df021288-bdef-4463-88db-98f22de89214=Role
```

**Admin consent** — this is the step that turns a *requested* permission into a
*granted* one. Until an admin consents, application permissions and admin-only
delegated permissions do nothing.
- **Portal:** App registration → *API permissions* → **Grant admin consent for
  \<tenant\>**. The status column flips to *Granted*.
- **CLI:**
  ```bash
  az ad app permission admin-consent --id "$APP_ID"
  ```

> **Least privilege:** request only what OpenVAS actually needs. A scanner rarely
> needs Graph at all — include §6 only if you have a concrete reason (e.g. reading
> group membership to map scan roles). Over-requesting is the most common Entra
> security finding.

---

## 3. Define app roles (operator vs viewer)

App roles let Entra — not a shared token — decide who may *operate* the scanner vs
only *view* reports. They surface as a `roles` claim in the issued token.

**Portal:** App registration → *App roles → Create app role* (twice):

| Display name | Value | Allowed member types | Description |
|---|---|---|---|
| Scan Operator | `Scan.Operator` | Users/Groups | Start and stop scans |
| Scan Viewer | `Scan.Viewer` | Users/Groups | View reports only |

**CLI** (patch the app's `appRoles` via Graph):
```bash
cat > approles.json <<'JSON'
[
 {"allowedMemberTypes":["User"],"displayName":"Scan Operator","value":"Scan.Operator",
  "description":"Start and stop scans","id":"11111111-1111-1111-1111-111111111111","isEnabled":true},
 {"allowedMemberTypes":["User"],"displayName":"Scan Viewer","value":"Scan.Viewer",
  "description":"View reports only","id":"22222222-2222-2222-2222-222222222222","isEnabled":true}
]
JSON
az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications(appId='$APP_ID')" \
  --headers "Content-Type=application/json" \
  --body "{\"appRoles\": $(cat approles.json)}"
```
(Generate your own role `id` GUIDs with `uuidgen` / `[guid]::NewGuid()`.)

---

## 4. Require user assignment, then assign users/groups

This is what makes the app an **object requiring permissions to use**: by default
*any* user in the tenant could sign in. Turn that off on the **Enterprise
Application** (service principal):

**Portal:** *Enterprise applications → OpenVAS Scanner → Properties* →
**Assignment required? = Yes**. Then *Users and groups → Add user/group* and pick
the user + the app role (`Scan Operator` / `Scan Viewer`).

**CLI:**
```bash
SP_ID=$(az ad sp show --id "$APP_ID" --query id -o tsv)      # SP objectId
# Require assignment:
az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$SP_ID" \
  --headers "Content-Type=application/json" \
  --body '{"appRoleAssignmentRequired": true}'

# Assign a user to the Scan Operator role:
USER_ID=$(az ad user show --id alice@contoso.com --query id -o tsv)
az rest --method POST \
  --uri "https://graph.microsoft.com/v1.0/users/$USER_ID/appRoleAssignments" \
  --headers "Content-Type=application/json" \
  --body "{\"principalId\":\"$USER_ID\",\"resourceId\":\"$SP_ID\",\"appRoleId\":\"11111111-1111-1111-1111-111111111111\"}"
```
Now only assigned users reach OpenVAS, and their token carries the matching role.

---

## 5. Secure the OpenVAS endpoint with Entra

There are **two** access paths; pick per audience:

### 5a. Interactive (human/browser) → ALB OIDC sign-in
AWS ALBs can require Entra sign-in *before* forwarding a request, via an
`authenticate-oidc` listener action — no code in the app. Point it at your tenant's
OIDC endpoints:

- Issuer: `https://login.microsoftonline.com/<tenant-id>/v2.0`
- Authorization: `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/authorize`
- Token: `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token`
- UserInfo: `https://graph.microsoft.com/oidc/userinfo`
- Client ID = `$APP_ID`, Client secret = an app client secret (`az ad app credential reset --id $APP_ID`).

```hcl
# Terraform sketch for the MCP ALB HTTPS listener:
default_action {
  type = "authenticate-oidc"
  authenticate_oidc {
    issuer                 = "https://login.microsoftonline.com/${var.tenant_id}/v2.0"
    authorization_endpoint = "https://login.microsoftonline.com/${var.tenant_id}/oauth2/v2.0/authorize"
    token_endpoint         = "https://login.microsoftonline.com/${var.tenant_id}/oauth2/v2.0/token"
    user_info_endpoint     = "https://graph.microsoft.com/oidc/userinfo"
    client_id              = var.entra_client_id
    client_secret          = var.entra_client_secret
    on_unauthenticated_request = "authenticate"
  }
}
# then forward to the MCP target group.
```
**Caveat:** this is a *browser redirect* flow. It's right for a future web UI, but it
**breaks a programmatic MCP client** (Claude Code sends a bearer token, it can't do
an interactive redirect). So use 5a for humans, 5b for the MCP API path.

### 5b. Programmatic (MCP API) → validate Entra-issued JWTs
Instead of (or alongside) the app's custom `ovm_…` tokens, have the MCP server accept
**Entra-issued access tokens** and validate them. Expose the API first:

- *Expose an API* → set Application ID URI `api://$APP_ID`, add a scope
  `access_as_user`.
- Clients request a token for `api://$APP_ID/.default`; the MCP server validates:
  - **signature** against `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys`
  - **`iss`** = `https://login.microsoftonline.com/<tenant-id>/v2.0`
  - **`aud`** = `api://$APP_ID` (or `$APP_ID`)
  - **`roles`** claim → map `Scan.Operator`→operator, `Scan.Viewer`→viewer.
  ```python
  # replaces StaticTokenVerifier in openvas_mcp/auth.py
  import jwt
  from jwt import PyJWKClient
  JWKS = PyJWKClient(f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys")
  def verify(token: str):
      key = JWKS.get_signing_key_from_jwt(token).key
      claims = jwt.decode(token, key, algorithms=["RS256"],
                          audience=f"api://{APP_ID}",
                          issuer=f"https://login.microsoftonline.com/{TENANT}/v2.0")
      roles = claims.get("roles", [])
      scopes = ["scans:read", "reports:read"] + (["scans:write"] if "Scan.Operator" in roles else [])
      return {"client_id": claims.get("preferred_username"), "scopes": scopes}
  ```
This makes Entra the single source of truth for *who* and *what role*, and lets you
layer **Conditional Access** (MFA, compliant device, location) on the sign-in.

---

## 6. (Optional) Give OpenVAS its own service identity

If OpenVAS/automation must call a protected API *as itself* (daemon / app-only),
add a **credential** and use the client-credentials flow:

```bash
# Add a client secret (prefer a certificate in production):
az ad app credential reset --id "$APP_ID" --display-name "openvas-cc" --years 1
# -> returns appId, password (secret), tenant. Store the secret in Secrets Manager.
```
Get a token and call Graph app-only:
```bash
TOKEN=$(curl -s -X POST \
  "https://login.microsoftonline.com/$TENANT/oauth2/v2.0/token" \
  -d "client_id=$APP_ID" -d "client_secret=$SECRET" \
  -d "scope=https://graph.microsoft.com/.default" \
  -d "grant_type=client_credentials" | jq -r .access_token)
curl -s -H "Authorization: Bearer $TOKEN" "https://graph.microsoft.com/v1.0/users?\$top=1"
```
The app-only permissions from §2 (and their admin consent) are what make this call
succeed — the service principal *is* the "object requiring permissions."

---

## 7. Verify & govern

- **Verify assignment is enforced:** sign in as an *unassigned* user → you should be
  blocked with *"needs admin approval / not assigned."*
- **Verify role claim:** decode the issued token (jwt.ms) and confirm `roles`.
- **Governance (recommended for a security tool):**
  - **Conditional Access:** require MFA + compliant device for the OpenVAS app.
  - **Access reviews:** periodically recertify who holds `Scan.Operator`.
  - **Credentials:** prefer certificates over secrets; rotate; set short lifetimes.
  - **Audit:** Entra sign-in + audit logs record every access and consent.

---

## 8. Mapping back to this project

| OpenVAS concept | Entra equivalent |
|---|---|
| Per-user `ovm_…` bearer token (role in Secrets Manager) | Entra-issued JWT with a `roles` claim (§5b) |
| `operator` / `viewer` role | App roles `Scan.Operator` / `Scan.Viewer` (§3) |
| `mcp_allowed_cidrs` (network allowlist) | Conditional Access (identity allowlist) + "assignment required" (§4) |
| `scanctl mcp-user add/remove` | App role assignment / removal (§4) |
| Shared secret trust | Admin-consented, auditable, revocable identity grants (§2) |

Net: Entra turns "who can run the scanner" from a shared secret into a governed,
auditable identity decision — which is exactly what you want for a dual-use security
tool.
