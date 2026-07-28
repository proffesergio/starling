# Starling Android client

Operator companion app: sign in, connect a Meta page via native SSO, and work
the comment inbox from a phone. It is a **REST + OAuth client** and nothing
more.

## What it is not

No `AccessibilityService`. No `QUERY_ALL_PACKAGES`. No overlays. The app never
drives another app's UI and never inspects what is installed. The installed
Facebook app is reached only through the Login SDK's own SSO handoff, which
needs no package query on our side. These boundaries are enforced by the
manifest (see the comment block there) and are not configurable.

## The one security rule

The device ships the Facebook **client token** (public by design) and forwards
a short-lived **authorization code** to the server. It never holds the app
secret. `POST /api/v1/oauth/meta/exchange` on the server performs the
code→token exchange with the secret and stores the page tokens encrypted. An
app secret embedded in an APK is extractable in minutes — that is why it is not
here.

## Building

This module was scaffolded without a bundled Gradle wrapper jar. Generate one
once with a local Gradle, then build normally:

```bash
cd client-android
gradle wrapper --gradle-version 8.11.1
./gradlew assembleDebug
```

Provide config via `gradle.properties` or `-P` flags:

```
SERVER_BASE_URL=http://10.0.2.2:8080     # 10.0.2.2 = host loopback from an emulator
FACEBOOK_APP_ID=<your app id>
FACEBOOK_CLIENT_TOKEN=<your client token>
```

`10.0.2.2` is how code inside an Android emulator reaches a server running on
the host machine.

## Install on the fleet

```bash
for s in $(adb devices | tail -n +2 | awk '{print $1}'); do
  adb -s "$s" install -r app/build/outputs/apk/debug/app-debug.apk
done
```

## Layout

```
app/src/main/java/com/starling/agent/
  AgentApp.kt         Application + Facebook SDK init
  MainActivity.kt     Compose UI: login, connect, inbox reply
  FacebookSso.kt      Login SDK wrapped as a suspend fun returning an auth code
  AgentViewModel.kt   State + server calls
  net/Api.kt          Retrofit interface + DTOs
  net/ServiceLocator.kt   Client with bearer-token interceptor
  data/TokenStore.kt  Operator token in DataStore
```
