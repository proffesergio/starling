# Android client — connecting to social apps installed on the phone

## The distinction this document exists to hold

There are two entirely different things you can do with a social app that is
already installed on a handset, and they look superficially similar:

| | Installed app as **identity provider** | Installed app as **automation surface** |
|---|---|---|
| Mechanism | Official SDK hands off an auth code | AccessibilityService drives its UI |
| Consent | User taps "Continue as…" and sees the scopes | None — the app is unaware |
| Platform stance | Documented, recommended, supported | Prohibited; detection is active |
| Revocable | Yes, from the user's app settings | No |
| What it yields | An OAuth token scoped to granted permissions | Whatever the UI can be made to do |

**This project uses the first and not the second.** The installed Facebook app
is used to obtain a token; the token then goes to the server, which publishes.
The phone never posts, never taps, and never reads another app's screen.

This is not a compromise position — SSO through the installed app is the
*better* flow. It is faster for the user, avoids re-entering a password, and is
what the SDK does by default.

## How Facebook Login actually behaves on Android

`LoginManager.logInWithReadPermissions()` resolves in this order:

1. **Native app SSO** — if the Facebook app is installed and a supported
   version, the SDK sends an intent to it. The user sees the account picker and
   scope list inside the Facebook app, approves, and control returns to your
   activity with an auth code.
2. **Chrome Custom Tab** — if the app is absent, the same flow runs in a tab
   sharing the browser's cookie jar, so an already-signed-in user still skips
   the password.
3. **Webview fallback** — last resort.

You get behaviour 1 for free by including the SDK. There is nothing to detect,
no package query, and no `QUERY_ALL_PACKAGES` permission — which matters,
because that permission triggers a Play Store policy review you do not want to
be having.

TikTok Login Kit and Google Sign-In follow the same pattern.

## Flow with this backend

```
Android app                Facebook app            Starling server
     │                          │                        │
     │  1. LoginManager.logIn() │                        │
     ├─────────────────────────►│                        │
     │                          │ user approves scopes   │
     │  2. auth code            │                        │
     │◄─────────────────────────┤                        │
     │                                                   │
     │  3. POST /oauth/meta/exchange { code }            │
     ├──────────────────────────────────────────────────►│
     │                                                   │ exchange code
     │                                                   │ → long-lived token
     │                                                   │ → page tokens
     │                                                   │ → seal + store
     │  4. { profiles: [...] }                           │
     │◄──────────────────────────────────────────────────┤
```

The auth code is short-lived and single-use, so passing it over the wire is
safe. **The page token never touches the device** — the server performs the
exchange with `META_APP_SECRET`, which the app does not have and must never
ship with. An app secret embedded in an APK is extractable in minutes.

## Server work required

The existing `/oauth/meta/start` and `/oauth/meta/callback` cover the browser
redirect flow. Native SSO needs one additional endpoint, because the SDK
returns the code directly rather than via a redirect:

```
POST /api/v1/oauth/meta/exchange
Authorization: Bearer <operator token>
{ "code": "<auth code from SDK>", "redirect_uri": "<SDK's redirect>" }
```

It reuses the existing exchange and storage path; only the state-nonce leg is
skipped, since the operator is already authenticated by their own token. That
authentication replaces what `state` was protecting against.

## Client dependencies

```kotlin
implementation("com.facebook.android:facebook-login:17.0.0")
```

```xml
<!-- AndroidManifest.xml -->
<meta-data android:name="com.facebook.sdk.ApplicationId"
           android:value="@string/facebook_app_id" />
<meta-data android:name="com.facebook.sdk.ClientToken"
           android:value="@string/facebook_client_token" />
<activity android:name="com.facebook.FacebookActivity"
          android:exported="false" />
```

Ship the **client token**, not the app secret. The client token is designed to
be public; the app secret is not.

## Scope of the Android app

In scope:

- Operator sign-in to Starling
- Connect a page via native SSO, forward the auth code
- Compose a post, upload media, schedule it (server publishes)
- Read the inbox, type a reply, send it (server posts it)
- Push notification when a profile needs re-auth

Out of scope, permanently:

- `AccessibilityService`
- `QUERY_ALL_PACKAGES` or probing which social apps are installed
- Any interaction with another app's UI
- Publishing directly from the device

The Play Store treats the first two as high-risk permissions requiring
justification at review. An app that has neither is materially easier to
publish, which is a practical reason to keep this boundary and not only a
policy one.

## Build order

1. `POST /oauth/meta/exchange` on the server (small; reuses existing code)
2. Android SSO screen — Facebook SDK, forward code, render returned profiles
3. Inbox + reply screen against `/social/inbox`
4. Composer against `content_queue`
5. FCM push for `needs_reauth`

Steps 3 and 4 are ordinary REST clients against endpoints that already exist
and are tested.
