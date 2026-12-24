# Web screens protocol

Status: **draft, v1, revision 8**. Nothing here is implemented yet. The
relay, the controller and the web client are all built against this
document, so change it first and the code second. Requirement words
(**must**, **must not**, **should**, **may**) are used in the RFC 2119
sense.

A *web screen* is a TV or kiosk that only ever opens
`https://web.anthias.io`. It has no local UI:

- it shows a pairing code;
- an operator types that code into an Anthias controller;
- from then on the controller manages it.

The TV is never configured on the device itself, with one exception: the
optional browser policy in [§1.3](#13-browser-support-and-the-local-network-access-risk).

## Contents

1. [Roles, ground rules and support boundary](#1-roles-ground-rules-and-support-boundary)
2. [Identities, encodings and signatures](#2-identities-encodings-and-signatures)
3. [Pairing and verification](#3-pairing-and-verification)
4. [Relay REST API](#4-relay-rest-api)
5. [Relay WebSocket and the signalling envelope](#5-relay-websocket-and-the-signalling-envelope)
6. [WebRTC session](#6-webrtc-session)
7. [Data-channel messages](#7-data-channel-messages)
8. [Media transfer](#8-media-transfer)
9. [Unpairing, reset and replacement](#9-unpairing-reset-and-replacement)
10. [The `anthias-webrtc` process](#10-the-anthias-webrtc-process)
11. [Failure behaviour](#11-failure-behaviour)
12. [Limits, timers and errors](#12-limits-timers-and-errors)
13. [Threat model](#13-threat-model)
14. [Reference deployments: the relay on Cloudflare Workers, the client on Cloudflare Pages](#14-reference-deployments)
15. [Release gates](#15-release-gates)
16. [Test vectors](#16-test-vectors)

## 1. Roles, ground rules and support boundary

### 1.1 Roles

| Role | What it is | Where it runs |
|---|---|---|
| **TV** | Anthias Web, managed-only build | `https://web.anthias.io`, a static site on Cloudflare Pages ([§14.2](#142-the-client-cloudflare-pages)), in a supported browser ([§1.3](#13-browser-support-and-the-local-network-access-risk)) |
| **Controller** | Anthias with controller mode on, plus the `anthias-webrtc` process | The operator's LAN |
| **Relay** | Rendezvous and signalling service | `https://relay.anthias.io`. The protocol doesn't depend on how it's built; [§14](#141-the-relay-cloudflare-workers-and-durable-objects) describes the reference deployment. |

### 1.2 Ground rules

These rules are part of the protocol, not just implementation advice.

- **The relay carries pairing and signalling only:**
  - pairing codes, claims and binding records;
  - signed envelopes for pairing, WebRTC offers, answers and ICE
    candidates, wake-ups and revocations.

  It never carries a manifest, a command, health, or a single byte of
  media. There is **no fallback** that makes it do so when the direct link
  is down.
- **No TURN, and no external STUN server.** Both peers use `iceServers:
  []`, so they gather only host candidates. ICE connectivity checks are
  still STUN packets, but they go directly between the two peers.
- **A TV and its controller must reach each other directly on the LAN.**
  Isolated networks (guest Wi-Fi with client isolation, separate VLANs
  without routing between them) are **not supported in v1**.
- **When the direct link is down, the TV keeps playing what it has.** The
  controller shows *why* it can't reach the screen
  ([§11](#11-failure-behaviour)). Nothing is rerouted.
- **The TV never opens an HTTP or WebSocket connection to the
  controller.** Only WebRTC.
- **Trust doesn't depend on any CA between TV and controller.**
  - Each side pins the other's identity key. Pinning becomes effective only
    after a PAKE run keyed by the code's secret part has confirmed it
    ([§3](#3-pairing-and-verification)).
  - The DTLS fingerprints sit inside signed offers and answers.
  - The public certificates on `web.anthias.io` and `relay.anthias.io`
    protect only the page and the relay connection.
- **Relay notices are advisory.** Nothing the relay says can, on its own,
  change a pin, wipe a TV or release content
  ([§9](#9-unpairing-reset-and-replacement)).

### 1.3 Browser support and the Local Network Access risk

Chrome's **Local Network Access** (LNA) permission covers `fetch` and
WebSockets from a public origin to private addresses. Chrome has also said
it plans to bring **WebRTC** under LNA permission checks. If that happens,
a TV without a policy can no longer reach its controller directly. This
design rests on what has been tested, not on WebRTC staying ungated.

**What has been tested** (the S0 spikes; results in the tracking issue):

- Chrome 158 on Linux in `--kiosk` mode, on a public HTTPS origin.
- A plain `fetch()` to a LAN address was held by an LNA prompt.
- A WebRTC data channel to an aiortc peer on the same LAN opened with no
  prompt. That held with aiortc on the host and with aiortc in a container
  on Docker's default bridge network ([§10.3](#103-networking)).

**Support matrix for v1:**

| Platform | Status |
|---|---|
| Chrome stable on Linux, kiosk | **Supported**; tested in S0 |
| ChromeOS kiosk (managed) | **Target**; release gate [G1](#15-release-gates) |
| Chrome stable on Windows, kiosk / Assigned Access | **Target**; release gate G1 |
| Edge and other Chromium browsers, macOS | Expected to work, **not supported** in v1 |
| Firefox, Safari, Android TV WebView, smart-TV built-in browsers | **Not supported** |

**Detecting and reporting.** The TV reports
`navigator.permissions.query({name: 'local-network-access'})` in its
health. The controller turns an ICE failure while that state is `prompt`
or `denied` into the status *Browser is blocking LAN access*, rather than
a generic *unreachable*.

**The fallback is a managed browser policy on the TV:**

```json
{ "LocalNetworkAccessAllowedForUrls": ["https://web.anthias.io"] }
```

S0 confirmed that this policy grants LNA for the origin.

> **Decision pending (product owner).** Using this policy as the
> documented fallback breaks "nothing to manage on the TV". The only
> alternative is relaying content, which breaks "no content through our
> infrastructure". If neither is accepted, a future Chrome change can make
> the two requirements impossible to meet together. Until the decision is
> made, this section documents the policy but doesn't promise it.

**There is never a silent fallback to TURN or the relay.**

## 2. Identities, encodings and signatures

### Keys

Both the TV and the controller have one long-term **ECDSA P-256** identity
key.

**TV**
- The key is generated with WebCrypto as **non-extractable**
  (`extractable: false`, usages `sign`) and stored in IndexedDB.
- Non-extractable stops the key being *exported* through the API. It does
  **not** stop a script running on the same origin from *using* it, and it
  isn't a guarantee against someone copying the browser profile
  ([§13](#13-threat-model)).
- The TV keeps its identity until a reset
  ([§9.3](#93-reset-on-the-tv)) or a verified revocation
  ([§9.1](#91-revocation)). After either, it generates a new one.

**Controller**
- The key is generated by `anthias-webrtc` on first start, and kept only
  in that process's volume ([§10](#10-the-anthias-webrtc-process)).

**DTLS certificates are not identities.** Each side may generate a fresh
certificate for every peer connection, and the TV **should**. A side that
keeps a certificate across sessions must replace it at least 7 days before
it expires, and must never use an expired one. Either way the fingerprint
is authenticated by the signed offer or answer
([§6](#6-webrtc-session)), so changing certificates never requires pairing
again.

### Encodings

| Thing | Encoding |
|---|---|
| Public key (`spki`) | DER SubjectPublicKeyInfo, **base64url without padding** |
| Identity (`tv_id`, `controller_id`) | `sha256(spki DER)`, **lowercase hex**, 64 characters |
| `pairing_id` | 16 random bytes chosen by the controller, lowercase hex |
| Signature | ECDSA P-256 with SHA-256, **IEEE P1363** format (`r ‖ s`, 64 bytes; what WebCrypto produces), base64url without padding. DER signatures are rejected. |
| Nonces and challenges | Random bytes, base64url without padding |
| Times | Wire `ts` fields are integers: **seconds** for REST requests, **milliseconds** elsewhere. Dates inside manifests are ISO 8601 UTC strings. |
| SHA-256 of media | lowercase hex |

### Signing rule

Every signature covers a **domain-separated byte string**: an ASCII label,
then the fields joined with a single `0x00` byte, then the body exactly as
sent. Numbers are written in decimal ASCII. Nothing is canonicalised and
JSON is never re-serialised: the verifier checks the signature over the
bytes it received, then parses them.

| Label | Used for | Section |
|---|---|---|
| `anthias-relay-req-v1` | Relay REST requests | [§4](#4-relay-rest-api) |
| `anthias-relay-ws-v1` | Relay WebSocket authentication | [§5](#5-relay-websocket-and-the-signalling-envelope) |
| `anthias-sig-v1` | End-to-end envelopes (pairing, signalling, revocation) | [§5](#5-relay-websocket-and-the-signalling-envelope) |
| `anthias-binding-v1` | The co-signed binding statement | [§3](#3-pairing-and-verification) |
| `anthias-manifest-v1` | Manifests | [§7](#7-data-channel-messages) |
| `anthias-pake-transcript-v1`, `anthias-pake-confirm-c-v1`, `anthias-pake-confirm-t-v1` | PAKE transcript hash and key confirmation (a hash and HMACs, not signatures) | [§3](#3-pairing-and-verification) |
| `anthias-restore-v1` | Fresh consent to restore a binding | [§11.1](#111-relay-outage-and-data-loss) |

## 3. Pairing and verification

Pairing follows the Magic Wormhole pattern.

- The code on the TV has two parts:
  - a **lookup part**, which goes to the relay so the controller can find
    the TV;
  - a **secret part**, which is generated on the TV and **never sent over
    any network**. It goes only from the TV's screen, through the
    operator's eyes, into the controller UI.
- The TV and controller then run a **PAKE** (password-authenticated key
  exchange), with the secret part as the password.
- Only a party that knows the secret can complete it, and every failed
  attempt burns the code.

### 3.1 The pairing code

The code is 12 symbols from the Crockford base32 alphabet
`0123456789ABCDEFGHJKMNPQRSTVWXYZ` (no `I`, `L`, `O` or `U`), shown in
three groups of four: **`K7QD-2XP4-HR9T`**.

| Part | Symbols | Bits | Made by | Goes over the network? |
|---|---|---|---|---|
| **Lookup** | The first 4 (`K7QD`) | 20 | The relay, from a CSPRNG. It's unique among live codes and tombstones, and created atomically with collision retries. | Yes: to the relay, and from the relay to the TV and the controller |
| **Secret** | The last 8 (`2XP4HR9T`) | 40 | **The TV**, from `crypto.getRandomValues`, mapping each byte `b` to `alphabet[b & 31]` | **Never.** It isn't sent to the relay, put in any envelope, logged, or stored after use. |

- **Typed input is normalised:**
  1. uppercase;
  2. drop `-`, spaces and tabs;
  3. map `O`→`0`, and `I` and `L`→`1`.

  Anything that isn't then exactly 12 alphabet symbols is refused **in the
  controller UI**, before anything is sent.
- **The controller sends only the lookup** to the relay
  ([§4](#4-relay-rest-api)). It keeps the secret in memory for the
  duration of this one PAKE attempt.
- **Lifetime:** 10 minutes. The TV asks for a new lookup when fewer than
  60 s remain, and always generates a **new secret** with it.

### 3.2 States

**TV:**

```text
unpaired ──claimed──▶ pake ──controller's confirmation verifies──▶ verified
    ▲                   │ any failure, abort or 2-min timeout:            │
    │                   │ the code is burned                              │
    │                   ▼                                                 │
    └── new code ◀── cooldown ──(48 failures in 24 h)──▶ paused           │
    ▲          (§3.4)                                    │                │
    └────────────── window clears ◀──────────────────────┘                │
    ▲                                                                     │
    └──────────────── verified revoke (§9.1) or reset (§9.3) ─────────────┘
```

**Controller, per screen:**

```text
claimed ─▶ pake ─(TV's confirmation verifies)─▶ verified ─▶ removed
             │ any failure, abort or timeout
             ▼
           aborted (the operator types the new code the TV shows)
```

**Rule:** until **both** sides are `verified`:

- neither sends or accepts a WebRTC offer;
- the controller releases no manifest, command or media;
- the TV trusts no pin.

### 3.3 The PAKE: SPAKE2

**Algorithm.** SPAKE2 over the Ed25519 group, in **asymmetric** mode:
side A is the controller and side B is the TV. This is the SPAKE2
construction used by Magic Wormhole. It **isn't** byte-compatible with the
RFC 9382 variant, and the two must not be mixed.

**Implementations to use:**

| Side | Implementation |
|---|---|
| Controller (`anthias-webrtc`, Python) | [`spake2`](https://pypi.org/project/spake2/) (python-spake2) **0.9**, the implementation behind Python Magic Wormhole |
| TV (browser) | The RustCrypto [`spake2`](https://crates.io/crates/spake2) crate **0.4**, compiled to `wasm32-unknown-unknown` with getrandom's `js` backend. It's the implementation behind `magic-wormhole.rs`. |
| Relay | Not involved. It never sees the secret, and can't run the PAKE. |

**Verified interoperable before this was written.** python-spake2 0.9 as
side A, against the `spake2` 0.4 crate as side B:

- with the identities below, both derived the same key, in three runs out
  of three;
- with a password that differed in one character, the keys differed;
- the crate builds for `wasm32-unknown-unknown`.

Neither library has had a published third-party audit. Both are widely
deployed through Magic Wormhole. An audit is a release question for the
product owner, not a protocol one.

**Inputs:**

| SPAKE2 input | Value |
|---|---|
| Password | The 8 secret symbols, normalised, as ASCII bytes (e.g. `2XP4HR9T`) |
| `idA` | `"anthias-c:" + controller_id` |
| `idB` | `"anthias-tv:" + tv_id` |

Both ids are bound into SPAKE2 itself, so the derived key is tied to both
identity keys.

**Messages.** All are envelopes ([§5](#5-relay-websocket-and-the-signalling-envelope))
signed with the sender's identity key. During pairing, those are the keys
the relay handed over, and the PAKE is what authenticates them.

1. **Claim.** The operator types the 12-symbol code. The controller claims
   the **lookup** ([§4](#4-relay-rest-api)) and gets the TV's `spki`. The
   relay tells the TV `claimed`, with the controller's `spki`.
2. **Controller → TV, `pake`:** `{"pairing_id": "<hex>", "msg": "<b64url SPAKE2 msg_A>"}`.
   The controller picks `pairing_id` (16 random bytes).
3. **TV → controller, `pake`:** `{"pairing_id", "msg": "<b64url msg_B>"}`.
   Each side now holds `K`, the SPAKE2 output (32 bytes).
4. **Both sides compute the transcript hash:**

   ```text
   T = SHA-256( "anthias-pake-transcript-v1" ‖ 0x00 ‖ pairing_id(16 raw bytes) ‖ lookup(4 ASCII) ‖ sha256(tv_spki) ‖ sha256(controller_spki) ‖ msg_A ‖ msg_B )
   ```

5. **Controller → TV, `pake_confirm`:** the controller confirms first.

   ```json
   { "pairing_id", "mac": "<hex HMAC-SHA256(K, 'anthias-pake-confirm-c-v1' ‖ 0x00 ‖ T)>",
     "controller_name", "created_at": <ms>, "controller_sig": "<binding statement signature>" }
   ```

   The TV checks `mac` in constant time.
   - **If it fails, the TV burns the code.** It sends `pair_abort` with
     `bad_confirm`, reports the failure to the relay
     (`POST /v1/tv/pair_failed`), and shows a **new** code: a new lookup
     and a new secret.
   - The TV never sends its own MAC before the controller's has verified,
     so a failed attempt tells the controller nothing beyond "wrong".
6. **TV → controller, `pake_confirmed`:**

   ```json
   { "pairing_id", "mac": "<hex HMAC-SHA256(K, 'anthias-pake-confirm-t-v1' ‖ 0x00 ‖ T)>", "tv_sig": "<b64url>" }
   ```

   Before sending this, the TV:
   1. verifies `controller_sig`;
   2. signs the binding statement itself;
   3. stores both signatures and the controller's `spki` as its **pin**;
   4. becomes `verified`.

   The controller becomes `verified` once `mac` and `tv_sig` verify. It
   then registers the binding as verified with the relay
   (`PUT /v1/pairings/{tv_id}/statement`).

**Binding statement:**

```text
"anthias-binding-v1" 0x00 pairing_id(hex) 0x00 tv_id 0x00 controller_id 0x00 created_at
```

Both sides keep it, signed by both. It's a record of the pairing.
Restoring a lost binding does **not** rely on it alone: that needs fresh
consent ([§11.1](#111-relay-outage-and-data-loss)).

**One attempt per code, enforced by the TV.**

- A code (lookup plus secret) gets exactly **one** PAKE run.
- The TV burns the code and shows a new one after any of these:
  - a bad `mac`;
  - a malformed message;
  - a second `pake` for the same code;
  - a `pair_abort`;
  - no `pake_confirm` within **2 minutes** of `claimed`.
- The TV's identity key is kept, because nothing was trusted.
- The new code appears only after the cooldown in
  [§3.4](#34-attempt-budget-enforced-by-the-tv).
- The operator types the new code; the controller UI says *The TV
  rejected the code. Enter the new code shown on the screen.*

**Why the attacks fail.**

- **The relay, or anyone who claims the lookup** (including a malicious
  controller), gets one online guess at a 40-bit secret per code, and then
  the code is burned. Knowing every value sent over the network doesn't
  help: SPAKE2 allows no offline dictionary attack on the transcript.
- **A relay that swaps keys** has to run the PAKE itself, under its own
  key, and so has to know the secret.

### 3.4 Attempt budget, enforced by the TV

The TV limits how many PAKE runs can fail. This matters because the relay
issues codes and could, if malicious, ignore its own rate limits.

**What counts as a failure.** A run counts once the TV has **sent
`msg_B`**: from that moment the other side has had its one password
guess. The run counts as failed if it then ends any way other than
`verified`, whether through a bad `mac`, a malformed or out-of-order
message, `pair_abort`, or the 2-minute timeout.

A code burned **before** the TV sent `msg_B` (e.g. `claimed` followed by
nothing) burns the code without counting, because no guess was possible.

**The counter:**
- It's stored **persistently** in IndexedDB, as the timestamps of failed
  runs on the TV's own wall clock (`Date.now()`).
- It **never** uses relay time: `/v1/time` only corrects signing
  timestamps.
- A timestamp in the future (the clock went backwards) is treated as now,
  so moving the clock can't shorten the window.

**The rules.** Let *k* be the number of consecutive failures since the
last success:

| Rule | Value |
|---|---|
| Cooldown before the next code is requested | `min(5 s × 2^k, 15 min)`: 10 s after the first failure, 20 s after the second … 15 min from the eighth on |
| Hard cap | **48 failed runs in any rolling 24 h**. At the cap the TV shows *Pairing paused: too many failed attempts* and requests no code until the oldest failure in the window is more than 24 h old. |
| Reset | A successful pairing, or a local reset ([§9.3](#93-reset-on-the-tv)), clears the counter |

With the cooldowns, 48 failures take at least about 10.6 hours, so the cap
of 48 is the limit that binds in any 24 h. Clearing the TV's site storage
also clears the counter. Whoever can do that already controls the TV
([§13](#13-threat-model)).

The bound for the whole service is in [§12](#12-limits-timers-and-errors).

## 4. Relay REST API

### Basics

- **Base URL:** `https://relay.anthias.io/v1`.
- Bodies are JSON, **at most 16 KiB**.
- **CORS:** allowed for `https://web.anthias.io` only.

### Clock

`GET /v1/time` is unauthenticated and answers `{"time": <ms>}`. Clients use
it to correct the `ts` they sign with, so a TV with a wrong clock can still
make signed requests. The TV reports the offset it measured in its health.

### Request signing

Every request other than `/time` is signed with this header:

```http
Anthias-Signature: key=<spki b64url>; ts=<unix seconds>; nonce=<16-64 base64url chars>; sig=<b64url>
```

The signature covers:

```text
"anthias-relay-req-v1" 0x00 METHOD 0x00 PATH 0x00 ts 0x00 nonce 0x00 hex(sha256(body))
```

- `PATH` excludes the host and the query string.
- For a request without a body, hash the empty string.
- The relay derives the caller's id from `key`. A caller never states its
  own id.

**The relay rejects the request** with `401 bad_signature` when:

- `|relay_time − ts| > 300 s`;
- the nonce was already seen for this key within 10 minutes;
- the signature doesn't verify.

**Atomicity.** The nonce check and its insertion are one atomic operation,
and so is consuming a claim. The nonce cache is **durable**: it survives a
relay restart ([§14](#141-the-relay-cloudflare-workers-and-durable-objects)).

### Endpoints

| Method and path | Signed by | Body | Success | Errors |
|---|---|---|---|---|
| `POST /v1/tv/pair` | TV | `{"device": {"ua", "screen": [w,h], "lang", "app_version"}}`; strings at most 256 characters | **201** `{"lookup", "expires_at", "ttl_s": 600}`. Replaces the TV's live lookup, and deletes any *unverified* binding of this TV. The TV adds its own fresh secret ([§3.1](#31-the-pairing-code)). | **409** `already_paired` `{"controller_id"}` when the TV has a verified binding. That's advisory: the TV trusts only its local pin. |
| `POST /v1/tv/pair_failed` | TV | `{"lookup"}` | **204**. A PAKE attempt on this lookup failed. The relay counts it as a **failed claim** against the claimant's key and IP. | 404 `code_invalid` |
| `POST /v1/claim` | Controller | `{"lookup"}`: the 4 lookup symbols only, never the secret | **200** `{"tv_id", "tv_spki", "device", "claimed_at"}`. Creates an *unverified* binding and notifies the TV. | 400 `code_malformed`, 404 `code_invalid`, 409 `code_claimed`, 429 |
| `PUT /v1/pairings/{tv_id}/statement` | Controller | `{"pairing_id", "created_at", "tv_sig", "controller_sig"}` | **204**. The binding becomes *verified*. The relay checks both signatures. | 400 `bad_statement`, 404 `not_paired` |
| `POST /v1/pairings/restore/challenge` | Either side | `{"pairing_id", "tv_id", "controller_id"}` | **200** `{"nonce", "expires_at"}`. The same nonce goes to both sides for that triple, for 10 minutes. | 409 `conflict` (a *different* binding is current for that TV) |
| `POST /v1/pairings/restore` | Either side | `{"pairing_id", "tv_id", "controller_id", "tv_spki", "controller_spki", "nonce", "consent_sig"}` | **202** while waiting for the other side's consent; **204** once the binding is recreated ([§11.1](#111-relay-outage-and-data-loss)) | 400 `bad_consent`, 409 `conflict`, 409 `revoked`, 410 `challenge_expired` |
| `DELETE /v1/pairings/{tv_id}` | Either side | `{"pairing_id", "revocation": <signed envelope>}` | **204** | 404 `not_paired`, 403 `not_authorised` |
| `GET /v1/pairings` | Controller | none | **200** `{"screens": [{"tv_id", "pairing_id", "verified", "online"}]}` | — |

**When the relay may delete a binding.** `DELETE` of a **verified**
binding needs a `revocation`: a `revoke` envelope signed by either side,
for that `pairing_id` ([§9.1](#91-revocation)). An unverified binding can
be deleted by either side with no revocation. The relay keeps a
`pairing_id` tombstone after a revocation, so that binding can't be
restored while the tombstone exists. The relay **doesn't keep or deliver**
the revocation itself ([§9.1](#91-revocation)).

**What the relay stores:**

| Record | Fields | Kept |
|---|---|---|
| Live code | `lookup`, `tv_id`, `tv_spki`, `device`, `expires_at`. Never the secret part, which the relay never sees. | Until claimed, or 10 min |
| Code tombstone | `lookup` | 10 min |
| Claimant of an unverified binding | Its key id and IP bucket, for `pair_failed` accounting | Until verified or deleted; may be in memory |
| Binding | `tv_id`, `tv_spki`, `controller_id`, `controller_spki`, `pairing_id`, `verified`, the co-signed statement, `last_seen` for each side | Until revoked, or 180 days unused |
| Revocation tombstone | `pairing_id` | 180 days |
| Restore challenge and consents | The triple, `nonce`, the consents received | 10 min |
| Nonce cache | Key id, nonce | 10 min, durable |
| Abuse counters | Bucket key, count | Per window ([§12](#12-limits-timers-and-errors)); may be in memory |

The relay keeps no controller names, no IP logs, no messages and no
content.

## 5. Relay WebSocket and the signalling envelope

### Connecting

Connect to `wss://relay.anthias.io/v1/ws?role=tv&id=<tv_id>` or
`?role=controller&id=<controller_id>`.

- **`id` is the client's own identity.** It's only a **routing hint**: it
  tells the relay where to put the socket
  ([§14.1](#141-the-relay-cloudflare-workers-and-durable-objects)).
- It isn't trusted. If the key that authenticates below doesn't hash to
  `id`, the relay closes the socket with **4401**.

1. The relay sends `{"t":"challenge","nonce":"<≥16 random bytes>","time":<ms>}`.
   The nonce is **single-use**.
2. Within 10 s, the client answers:

   ```json
   { "t": "auth", "spki": "<b64url>", "sig": "<b64url>" }
   ```

   The signature covers `"anthias-relay-ws-v1" 0x00 role 0x00 nonce`.
3. The relay replies with `ready`:

   ```json
   { "t": "ready", "id": "<hex>", "role": "tv",
     "bindings": [ { "peer_id": "<hex>", "peer_spki": "<b64url>", "pairing_id": "<hex>", "verified": true } ] }
   ```

**Failures:**
- If the authentication fails, the relay closes with **4401**.
- If no valid `auth` arrives within 10 s, it closes with **4408**.
- If too many sockets are already waiting to authenticate in the same
  object, it closes with **4503**. The client backs off normally.
- One socket per identity: a newer socket closes the older one with
  **4409**.
- **4302** means *reconnect now*: the relay has moved where this
  identity's socket belongs (e.g. right after `claimed`). The client
  reconnects at once, without backoff, and this doesn't count as a failure.

**`ready.bindings` is advisory.**

- A TV **must not** replace or drop its local pin because of it.
- If the list doesn't contain the TV's verified binding, the TV keeps its
  pin, keeps playing, and starts a **fresh-consent restore**
  ([§11.1](#111-relay-outage-and-data-loss)). The controller does the same
  when its list is missing a verified screen.

### Relay → client notices (all advisory)

| `t` | To | Fields | Meaning |
|---|---|---|---|
| `claimed` | TV | `controller_id`, `controller_spki` | The TV's lookup was claimed: start the PAKE ([§3.3](#33-the-pake-spake2)). There is no name here; it arrives in `pake_confirm`. |
| `binding_removed` | Both | `peer_id`, `pairing_id` | The relay no longer has the binding. **Not** a revocation: only a signed `revoke` is. |
| `presence` | Both | `peer_id`, `online` (bool) | A bound peer connected to the relay or disconnected |
| `error` | Both | `code`, `message`, `ref` | E.g. `peer_offline`, `not_paired`, `too_large`, `rate_limited` |

A claim for a TV that is offline is delivered as `claimed` when it next
connects, if the claim is still within its 10 minutes.

### The envelope

The relay forwards envelopes between bound peers (verified or not) and
**never interprets them**.

- Client → relay: `{"t":"sig","to":"<peer id>","env":{…}}`.
- Relay → peer: `{"t":"sig","from":"<sender id>","env":{…}}`. The relay
  sets `from` from the socket's authenticated identity.

`env`:

```json
{
  "v": 1,
  "gen": "<pairing_id hex>",
  "kind": "<see below>",
  "session": "<uuid v4 or empty>",
  "neg": 1,
  "seq": 1,
  "body": "<JSON text>",
  "sig": "<b64url>"
}
```

The signature covers:

```text
"anthias-sig-v1" 0x00 v 0x00 gen 0x00 from_id 0x00 to_id 0x00 kind 0x00 session 0x00 neg 0x00 seq 0x00 body
```

| `kind` | Sent by | `session` / `neg` | `body` |
|---|---|---|---|
| `pake`, `pake_confirm`, `pair_abort` | Controller | empty / 0 | [§3.3](#33-the-pake-spake2) |
| `pake`, `pake_confirmed`, `pair_abort` | TV | empty / 0 | [§3.3](#33-the-pake-spake2) |
| `knock` | Controller | empty / 0 | `{}`: "please send a `wake`" |
| `wake` | TV | empty / 0 | `{"challenge": "<b64url 16 bytes>", "reason": "start" \| "online" \| "visible" \| "lost" \| "knock" \| "restart"}` |
| `offer` | Controller | a **new** uuid / 1 for an initial offer; the **current** session / current `neg` + 1 for an ICE restart | `{"sdp", "challenge": "<echo of a TV challenge>"}` |
| `answer` | TV | the session / `neg` of the offer it answers | `{"sdp"}` |
| `ice` | Either | the current session / `neg` | `{"candidate": "<a=candidate line, or empty for end-of-candidates>", "mid": "0"}` |
| `bye` | Either | the current session / any | `{"reason"}` |
| `revoke` | Either | empty / 0 | `{"reason"}` ([§9.1](#91-revocation)) |

### Receiver rules: the replay and session state machine

Every envelope:

1. `from` must be the expected peer. Before verification, that's the key
   from `claimed` (on the TV) or from the claim response (on the
   controller). After verification, it's the **pin**.
2. `sig` must verify with that key.
3. `v` must be `1`.
4. `gen` must equal the current `pairing_id`. During pairing, the TV takes
   `pairing_id` from the first `pake` it accepts for the current code.

**Pairing messages** are accepted only in state `pake`, in the order of
[§3.3](#33-the-pake-spake2). Each `kind` is accepted once per `pairing_id`.
Anything out of order burns the code on the TV.

**Sessions** (only when both sides are `verified`):

- **The TV issues a fresh 16-byte `challenge`** in every `wake`. It
  remembers at most the last 4 challenges, each for 120 s on its
  *monotonic* clock.
- **Every offer must echo a challenge** that the TV is still holding and
  hasn't used. The TV then marks it used. Freshness therefore never
  depends on the two clocks agreeing, and a replayed offer is always
  rejected.
- **A negotiation is the pair (`session`, `neg`).** Each side holds at
  most one current session, and inside it the current `neg`.
- **The TV accepts an offer in exactly two cases:**
  1. **Initial offer:** `session` is a new uuid, not current and not in
     the retired list, and `neg` = 1. This is accepted **even when the TV
     has no current session**, e.g. right after a reload. It's the only way
     a session starts. The new session becomes current. The TV closes any
     older peer connection, and adds the old id to the retired list (last
     16).
  2. **ICE restart:** `session` is the current one, and `neg` is exactly
     the current `neg` + 1. The TV asks for one with a `wake` whose reason
     is `restart`, so the challenge is fresh. `neg` becomes current.
- **Everything else is ignored:** an offer for a retired session, an
  equal or lower `neg`, a skipped `neg`, or a used or expired challenge.
- **`answer`:** the controller accepts it only for the negotiation it
  offered most recently. That holds **even if it has no established
  session yet**, which is the controller's half of the initial-offer
  exception. An answer for an older `neg`, or for another session, is
  ignored.
- **`ice`:** accepted only for the current (`session`, `neg`) on each side.
  Candidates for an older `neg` are ignored.
- **`seq`** is per sender per session. It increases strictly across all
  messages and all negotiations of that session, and starts again at 1 in
  a new session.
- **`bye`:** accepted only for the current `session`. It closes that
  session, and its id joins the retired list.
- **Outside a session:** a side with no current session accepts only
  pairing messages (in state `pake`), `knock`, `wake`, `revoke`, and the
  initial-offer exceptions above.
- **`knock`** can be replayed harmlessly: all it does is make the TV send
  a `wake`. The TV sends at most one `wake` per 5 s.

**Relay forwarding:**

- The relay forwards a `sig` only between peers that share a binding.
  Otherwise it answers `error not_paired`.
- If the peer has no socket, it answers `error peer_offline`.
- It queues nothing.
- Each frame is at most **64 KiB**. Each socket may send **20 messages per
  second**, with bursts up to 50.

**Keepalive.** A client sends exactly `{"t":"ping"}` (those 12 bytes, no
whitespace) every 30 s, and the relay answers exactly `{"t":"pong"}`. The
byte-exact form lets the relay answer without waking up. A client that
hears nothing for 75 s reconnects.

**Reconnecting** follows [§12](#12-limits-timers-and-errors): the backoff
runs from 5 s to 300 s with ±20% jitter. After a relay-side close other
than 4302, the first attempt is spread over 0–30 s.

## 6. WebRTC session

- **The controller always makes the offer**, after a `wake`. When it wants
  a session and has no fresh `wake`, it sends `knock` first.
- **`RTCPeerConnection` configuration:**

  ```js
  { iceServers: [], bundlePolicy: 'max-bundle' }
  ```

  `anthias-webrtc` **must** pass `RTCConfiguration(iceServers=[])`
  explicitly. With no configuration, aiortc falls back to a public STUN
  server.
- **Data channels, created on both peers** with the same parameters,
  before the offer on the controller and before the answer on the TV:

  | Label | `id` | Settings | Content |
  |---|---|---|---|
  | `ctl` | 0 | `negotiated: true`, ordered, reliable | JSON text ([§7](#7-data-channel-messages)) |
  | `media` | 1 | `negotiated: true`, ordered, reliable | Binary frames ([§8](#8-media-transfer)) |

- **DTLS pinning comes from the signatures.** The `a=fingerprint` lines
  sit inside the signed `offer` and `answer`. Each peer refuses any DTLS
  certificate that doesn't match.
- **Message size:** `maxMessage = min(sctp.maxMessageSize, 65536)`, read
  after the connection opens. If the remote side doesn't advertise a
  limit, it's 65536. No message on either channel may be larger.
- **Candidates:**
  - the TV gathers only mDNS `.local` host candidates, which is Chrome's
    default;
  - the controller offers the host's LAN IPv4 addresses on its published
    port range ([§10.3](#103-networking));
  - the controller learns the TV's address from the TV's connectivity
    checks, as a peer-reflexive candidate.
- **Failure handling:**
  - **ICE not connected within 15 s:** the session fails, and the
    controller retries with a backoff from 30 s to 15 min. A `wake` from
    the TV restarts the backoff.
  - **`disconnected` for 10 s:** the controller does one ICE restart: it
    sends `knock`, the TV answers with a `wake` whose reason is `restart`,
    and the controller sends an offer in the same `session` with `neg` + 1
    ([§5](#5-relay-websocket-and-the-signalling-envelope)). If that fails
    too, the session fails.
- **Nothing falls back to the relay.**

## 7. Data-channel messages

### Basics

- `ctl` carries UTF-8 JSON objects, each with a `t` type. A receiver
  **ignores** a `t` it doesn't know.
- A request carries an `id`, an integer unique per session and per sender.
- **Sizes are measured in encoded bytes.** Every `ctl` message, as
  UTF-8-encoded JSON, is at most `maxMessage` bytes.
- **Splitting large messages.** A message that would exceed that limit is
  split:
  1. Encode the whole message as UTF-8.
  2. Cut the bytes into slices of at most `floor((maxMessage − 256) × 3 / 4)`
     bytes. That leaves room for the wrapper and the base64 expansion,
     whatever characters the message contains.
  3. Send each slice as
     `{"t":"part","pid":<int>,"idx":<0..n-1>,"n":<n>,"data":"<base64url of the slice>"}`.
     The sender checks that each `part` really encodes to at most
     `maxMessage` bytes.
  4. The receiver decodes the slices, joins them in `idx` order, and
     parses the result as one UTF-8 JSON message.
- **Limits on reassembly,** scoped per sender and per session:

  | Limit | Value |
  |---|---|
  | `pid` | Unique within the scope; never reused |
  | One assembled message | At most **4 MiB**; `n` must fit within that |
  | Assemblies open at once | At most **2** |
  | Bytes held across all open assemblies | At most **8 MiB** |
  | Lifetime | **30 s** after the last part of that assembly arrived |

  - The receiver **discards** an assembly that breaks a limit: an unknown
    or repeated `idx`, a changed `n`, too large, too many, expired, or bad
    base64.
  - After **3** discarded assemblies in one session, it closes the session
    with `bye` and reason `protocol`.

### Hello and welcome

The TV sends `hello` as soon as `ctl` opens:

```json
{ "t": "hello", "proto": 1, "app_version": "26.12.0", "tv_id": "<hex>",
  "applied_revision": 6, "has_binding_statement": true, "health": { … } }
```

The controller answers:

```json
{ "t": "welcome", "proto": 1, "controller_name": "Lobby controller",
  "time": 1764583200123, "rate_limit_bps": 4194304 }
```

- A `proto` mismatch means `bye` with reason `proto`. The TV shows
  *Update needed*.
- `time` lets the TV report its clock offset. Scheduling uses the TV's own
  clock.

### Manifest (controller → TV)

```json
{ "t": "manifest", "body": "<JSON text>", "sig": "<b64url>" }
```

The signature covers `"anthias-manifest-v1" 0x00 tv_id 0x00 body`.

`body`:

```json
{
  "v": 1,
  "pairing_id": "<hex>",
  "revision": 7,
  "issued_at": "2026-12-01T10:05:00Z",
  "tv_id": "<hex>",
  "settings": { "player_name": "Lobby left", "screen_rotation": 0, "shuffle_playlist": false,
                "default_duration": 10, "default_streaming_duration": 300, "show_splash": true,
                "use_24_hour_clock": false, "date_format": "mm/dd/yyyy", "audio_muted": true },
  "assets": [
    {
      "asset_id": "8c1f…",
      "name": "Spring promo",
      "mimetype": "video",
      "uri": null,
      "media": { "sha256": "<hex>", "size": 104857600, "ext": "mp4" },
      "start_date": "2026-12-01T00:00:00Z",
      "end_date": "2027-01-01T00:00:00Z",
      "duration": 0,
      "is_enabled": true,
      "play_order": 0,
      "nocache": false,
      "skip_asset_check": false,
      "play_days": [1, 2, 3, 4, 5, 6, 7],
      "play_time_from": null,
      "play_time_to": null,
      "metadata": { "refresh_interval_s": 0 }
    }
  ]
}
```

**Field rules:**

- Field names and meanings follow Anthias's `/api/v2` assets and Anthias
  Web's `Asset` type.
- **Media is identified by content:** `media.sha256` plus `size`. The same
  hash always means the same bytes. A changed file is a different hash.
- A web page or stream asset has `uri` (`https://…`) and no `media`.
- `duration: 0` on a video means the TV measures it.
- `revision` increases per TV and never goes backwards, including after a
  controller restore ([§10.2](#102-internal-api)).
- `settings` contains only what makes sense in a browser.

**What the TV does with a manifest:**

1. **Verify it:** the signature with the pin, `tv_id`, and that
   `pairing_id` is the current pairing. Otherwise `ack` `rejected`.
2. **Check the revision.** Lower than the applied revision: ignore it and
   `ack` with the applied revision. Equal: `ack applied`.
3. **Check the space.** If the media it doesn't have yet won't fit with
   10% headroom (`navigator.storage.estimate()`), answer `ack failed
   storage_full` and change nothing.
4. **Download** what's missing ([§8](#8-media-transfer)), and report
   `ack downloading` at most every 2 s.
5. **Switch over in one step.** When every file is present, written and
   verified, apply the playlist and settings in one document write. Then
   delete files that no applied manifest refers to, and `ack applied`.
6. **A newer manifest during step 4** replaces the pending one. Partial
   and finished files are kept if the new manifest needs them.

Files are stored as `media/<sha256>.<ext>`. That's **immutable**, so a
pending revision can never overwrite a file the applied revision is
playing.

### Ack (TV → controller)

```json
{ "t": "ack", "revision": 7, "state": "downloading | applied | failed | rejected",
  "progress": { "bytes_done": 52428800, "bytes_total": 104857600 },
  "durations": { "8c1f…": 31.5 },
  "error": { "code": "storage_full | bad_manifest | media_failed | quota | internal", "message": "…", "sha256": "<hex>" } }
```

### Commands (controller → TV)

```json
{ "t": "cmd", "id": 12, "cmd": "next" }
```

| `cmd` | Arguments | Effect |
|---|---|---|
| `next`, `previous` | none | Skip in the current rotation |
| `show` | `asset_id` | Play that asset now, then continue the rotation |
| `display` | `state`: `"on" \| "off"` | `off` draws a black overlay and pauses playback |
| `reload` | none | Reload the page |
| `reset_token` | `token`, `expires_at` | Issue a controller-authorised reset ([§9.3](#93-reset-on-the-tv)) |

The TV answers `{"t":"cmd_result","id":12,"ok":true}`, or `ok: false` with
`error` set to `unknown_asset`, `unsupported` or `busy`.

**Unpairing is not a command.** It's a signed `revoke`
([§9.1](#91-revocation)), which can also travel on `ctl` as
`{"t":"revoke","env":{…}}`.

### Health (TV → controller)

Sent in `hello`, then as `{"t":"health","health":{…}}`:

- whenever a warning changes;
- at least every **15 min**;
- at most once every **10 s**.

```json
{
  "uptime_s": 86400,
  "playing": "8c1f…",
  "applied_revision": 7,
  "storage": { "used": 1288490188, "quota": 64424509440, "persisted": true },
  "device_memory_gb": 4,
  "screen": [1920, 1080],
  "ua": "Mozilla/5.0 (X11; CrOS x86_64 …) … Chrome/158.0.0.0 …",
  "lna_permission": "granted | prompt | denied | unsupported",
  "extension": false,
  "clock_offset_ms": -420,
  "errors": [ { "at": 1764583100000, "asset_id": "8c1f…", "kind": "decode", "message": "…" } ],
  "unsupported": ["under_voltage", "storage_wear", "load", "temperature"]
}
```

### Heartbeat

Either side sends `{"t":"ping"}` every **30 s** when nothing else has been
sent, and the other answers `{"t":"pong"}`. A peer that has sent nothing
for **90 s** is treated as gone, and the session ends with `bye`.

## 8. Media transfer

The **TV pulls** files one at a time, addressed by **SHA-256**.

### Request (TV → controller, on `ctl`)

```json
{ "t": "get", "req": 31, "sha256": "<hex>", "offset": 0 }
```

- `req` is unique per session and never reused. `offset` is at most
  `size`.
- **Authorisation:** the controller serves a `sha256` only if it appears
  in a manifest it has sent to **this TV**, whether the applied one or a
  pending one. Otherwise it answers `get_error` with
  `code=not_authorised`.

### Frames (controller → TV, on `media`)

```text
 0      4               12
 +------+---------------+--------------------------------------+
 | req  | offset        | payload                              |
 | u32  | u64           | 0 .. (maxMessage − 12) bytes         |
 +------+---------------+--------------------------------------+
   big-endian
```

- **Frames for a `req` arrive in order and are contiguous.** Each `offset`
  equals the previous offset plus the previous payload length, starting at
  the `offset` that was requested.
- **The end of a file is a frame with an empty payload, at `offset =
  size`.** Because it travels on the same ordered channel, it can never
  overtake data. A zero-length file is a single end frame at offset 0.

### Errors and queueing (controller → TV, on `ctl`)

```json
{ "t": "get_error", "req": 31, "code": "not_authorised | not_found | changed | io" }
```

```json
{ "t": "get_queued", "req": 31, "position": 2 }
```

`get_queued` is advisory. The controller serves the request when its turn
comes; the TV doesn't resend.

### Cancel (TV → controller)

```json
{ "t": "cancel", "req": 31 }
```

The controller stops sending for that `req`. The TV discards any later
frames for it; `req` values are never reused, so no further draining is
needed.

### On the TV

- **Write to a partial file:** `media/.partial/<sha256>`, through a
  `FileSystemSyncAccessHandle` in a worker.
- **Commit progress only after a flush.** After each `flush()`, record the
  *committed length* next to the file. A resume (`get` with that offset)
  always starts from the committed length, never from the file's apparent
  size.
- **A file is complete only when all of these hold:**
  1. the end frame has arrived;
  2. the contiguous bytes received equal `size`;
  3. the final `flush()` has resolved;
  4. the SHA-256 of the file on disk equals `sha256`, computed with a
     streaming implementation while reading it back.

  Only then is the file moved to `media/<sha256>.<ext>`.
- **A gap, an overlap, or an offset outside `[0, size]`** cancels the
  transfer, truncates back to the committed length, and retries.
- **A hash mismatch** deletes the partial file and starts again from 0.
  After **3 mismatches** for the same `sha256`: `ack failed media_failed`.
- **A full disk** (`QuotaExceededError`) cancels the transfer, keeps the
  partial file, answers `ack failed storage_full`, and keeps the applied
  playlist.
- **After a crash or reload,** partial files whose hash isn't in a pending
  manifest are deleted. The rest resume from their committed length.
- **One `get` in flight per TV.**

### On the controller

- **Snapshots.** `anthias-webrtc` opens the file once for each request
  and checks its size. It hashes a file before serving it for the first
  time, and caches the result by `(path, size, mtime_ns, inode)`.
  - If the content no longer matches `sha256`, the answer is
    `get_error changed`.
  - If the file changes during a transfer, the transfer stops with
    `changed`.
- **Flow control** (values from S0, where 512 MB transferred with no
  losses):

  | Setting | Value |
  |---|---|
  | Stop sending when `bufferedAmount` on `media` is above | **4 MiB** |
  | Resume below (`bufferedAmountLowThreshold`) | **1 MiB** |
  | Payload per frame | `maxMessage − 12` (65,524 bytes at the default limit) |

- **Rate cap:** a token bucket at `rate_limit_bps`.
  - The provisional default is **4 MiB/s**, until release gate
    [G3](#15-release-gates) sets the real one from a Pi 4 measured while
    it plays content.
  - `0` means uncapped.
- **Fair queue:** one TV transfers at a time, across all screens. The
  scheduler goes round-robin over the waiting TVs, at most **16 MiB** per
  turn. Each waiting request gets `get_queued`, and nothing waits forever.
- **Control traffic is never queued behind media.** A frame is at most
  64 KiB, which bounds how long a `ctl` message can wait. SCTP doesn't
  guarantee interleaving, so G3 also measures the delay under load.

## 9. Unpairing, reset and replacement

### 9.1 Revocation

A **revocation** is a `revoke` envelope, signed by one side for the
current `pairing_id`.

**When the TV receives one** from its pinned controller, over the relay or
on `ctl`, it:

1. writes a durable *reset in progress* marker;
2. wipes the binding statement, pin, manifests, media and partial files,
   and its identity key;
3. generates a new key, and goes back to `unpaired`.

**When the controller receives one** from a pinned TV, it marks the screen
*removed by the TV*.

**The relay:**
- deletes a verified binding only when it receives a revocation
  ([§4](#4-relay-rest-api));
- keeps a tombstone for that `pairing_id` (no envelope);
- **doesn't store or deliver revocations.** Delivering a revocation is the
  job of the side that made it, and orphan expiry is the accepted
  fallback.

**Nothing else wipes a TV.** That includes `binding_removed`, a missing
`ready.bindings` entry, a `409` from the relay, and the 180-day expiry.
In those cases the TV keeps its pin and its cached playback, and
restoring the binding ([§11.1](#111-relay-outage-and-data-loss)) brings
the relay back in line.

**"Remove screen" on the controller:**
1. Sign a `revoke`, and send it on `ctl` if a session is up, and over the
   relay if the TV is online there.
2. `DELETE` the relay binding, with that revocation.
3. Keep the `DELETE` in the outbox ([§10.2](#102-internal-api)) and retry
   until the relay accepts it. The controller's key still exists, so it can
   always sign a fresh request.

**If the TV was offline**, it never receives the revocation. That's
accepted:
- the binding is gone, so the relay forwards nothing to or from it;
- the TV keeps its pin and its cached playlist, gets no updates, and shows
  *Controller unreachable*;
- its restore attempts fail, because the controller won't consent
  ([§11.1](#111-relay-outage-and-data-loss)).

A TV in that state is decommissioned with a local reset ([§9.3](#93-reset-on-the-tv)).

### 9.2 Replacing a screen

When a TV loses its storage, it is a **new TV**: it has a new key and
shows a code. There's no way to reclaim the old identity unattended, and
nothing is inferred from its name or IP.

The controller offers **Replace screen**:
1. The operator pairs the new TV.
2. The controller moves the old screen's name, playlist and settings to
   it.
3. It revokes the old binding.

### 9.3 Reset on the TV

`/reset` exists for recovering a TV whose controller is gone, or for
re-provisioning one.

**Safety rules:**
- **Loading `/reset` never deletes anything.**
  - The page shows the TV's state, its `tv_id` (first 12 hex characters)
    and instructions.
  - **Framing is refused by the HTTP header** `Content-Security-Policy:
    frame-ancestors 'none'`, served on every page of the app
    ([§14.2](#142-the-client-cloudflare-pages)). That's the primary control.
  - **Defence in depth:** the whole app, not only `/reset`, also checks
    `window.top === window.self` before it does anything else. In a frame
    it renders a blank page and never opens IndexedDB, the identity key or
    the relay connection. On top of that, Chrome partitions storage for
    third-party frames, so a framing page would get an empty partition
    without the TV's key anyway.
  - Wherever a reset is triggered, it still needs the controller's token
    or the typed `tv_id` prefix below. Loading the page alone never resets.
  - All content frames on `web.anthias.io` are sandboxed **without**
    `allow-top-navigation`, so playlist content can't navigate the TV to
    `/reset`.
- **A reset authorised by the controller.**
  1. The controller sends `cmd reset_token` with a random `token`.
  2. The TV stores the token, single-use, expiring after 15 min.
  3. The controller shows the URL `/reset#token=<token>`. Loading it
     within that window resets the TV.

  This is for re-provisioning from the controller UI. A plain revocation
  is usually simpler.
- **A local recovery by the kiosk administrator, for a lost controller.**
  Loading `/reset#confirm=<first 12 hex of tv_id>` shows a 30-second
  countdown, then resets.
  - The TV shows the prefix on screen, and the controller's Screens page
    has it too.
  - So it takes someone who can both read the screen and change the kiosk
    URL. A link inside content can't do it, because it doesn't know the
    prefix and can't navigate the top frame.

**What a reset does:**
1. Writes the *reset in progress* marker.
2. **Best effort, only if online right now:** signs a `revoke`, sends it
   on `ctl` and over the relay, and sends a signed relay `DELETE`. A
   failure doesn't stop the reset. Nothing is pre-signed or kept for
   later.
3. Wipes everything listed in [§9.1](#91-revocation), including the
   identity key.

A reset works offline. If the page is interrupted, the marker makes it
finish on the next load.

**When the revocation doesn't get through, the binding is orphaned. That's
accepted:**
- the controller shows the screen as *not responding*;
- the operator can remove it, which the controller can always sign;
- otherwise the relay deletes the binding after **180 days** in which the
  TV side hasn't authenticated.

## 10. The `anthias-webrtc` process

### 10.1 Responsibilities

WebRTC runs in its own process, in its own container in the compose file.

| `anthias-webrtc` owns | `anthias-server` owns |
|---|---|
| The controller identity key (its own volume, encrypted with the controller vault key) | The database: screens (`Node` with `transport = "web"`), pairing state, revisions, health, acks |
| The relay connection, REST and WebSocket | The Screens page: add a web screen (type the 12-symbol code), Remove and Replace screen |
| The PAKE and pairing messages, peer connections, data channels, the `ctl` protocol | Building manifests (`mirror.py`'s manifest backend) |
| Signing envelopes, binding statements and manifests | The media files themselves |
| Hashing media, the media queue, flow control, the rate cap | Settings, including the rate cap |
| The durable outbox for events and revocations | — |

### 10.2 Internal API

`anthias-webrtc` serves HTTP on the compose network only (port 8090, never
published). Every request carries `Authorization: Bearer
<WEBRTC_INTERNAL_TOKEN>`, a shared secret generated at install.

| Call | Body | Answer |
|---|---|---|
| `GET /health` | none | `{"boot_id", "relay": "connected", "controller_id", "spki", "sessions": {"active", "capacity"}}` |
| `POST /claim` | `{"code"}`: all 12 symbols. `anthias-webrtc` sends only the lookup to the relay, and keeps the secret in memory for this one attempt. Neither process logs or stores the secret. | **200** `{"tv_id", "device"}` once the PAKE has finished: `verified`, or `aborted` with a `reason` such as `rejected_by_tv`. **409** `capacity` once the supported-screen limit is reached ([§10.3](#103-networking)). |
| `DELETE /screens/{tv_id}` | `{"reason"}` | **202**. Revokes ([§9.1](#91-revocation)). |
| `PUT /screens/{tv_id}/manifest` | `{"manifest": <body, unsigned>, "paths": {"<sha256>": "<path>"}}` | **202**. Signed and delivered when a session is up; only the latest is kept per screen. `paths` authorises exactly those files for this TV ([§8](#8-media-transfer)), and must be under the assets directory. |
| `POST /screens/{tv_id}/command` | `{"cmd", …}` | **200** `{"ok", "error"}` once the TV answers (10 s timeout), or **409** `not_connected` |
| `PUT /settings` | `{"rate_limit_bps", "controller_name"}` | 204 |

**Events, `anthias-webrtc` → `anthias-server`**

- Sent as `POST http://anthias-server:8080/api/internal/web-screens/events`,
  with the same token.
- **Durable outbox.** Each event is written to `anthias-webrtc`'s own
  SQLite store before it is sent, and deleted once a `2xx` comes back.
  Delivery retries with backoff.
- **Fields on every event:** `event_id` (a uuid), `boot_id`, `tv_id`, and
  `seq`, which increases per `tv_id` and is persisted across restarts.
- **The receiver** drops events whose `event_id` it has already seen, and
  applies events for one `tv_id` in `seq` order. So a `downloading` that
  arrives late never overrides an `applied`.

| `type` | Fields |
|---|---|
| `pairing` | `state`: `claimed \| pake \| verified \| aborted`, `reason` |
| `presence` | `relay_online` |
| `session` | `state`: `connecting \| connected \| unreachable \| lna_blocked \| capacity`, `detail` |
| `hello` | `app_version`, `applied_revision`, `health` |
| `health` | `health` |
| `ack` | The `ack` fields |
| `revoked` | `by`: `tv \| controller` |

**After a restart:**
- When `anthias-webrtc`'s `boot_id` changes, `anthias-server` sends every
  screen's current manifest and the settings again.
- When `anthias-server` restarts, nothing is lost: undelivered events are
  still in the outbox.
- **After restoring a controller backup,** `anthias-server` sets each
  screen's next revision to `max(stored, last applied_revision reported by
  the TV) + 1`. That keeps revisions from going backwards.

`anthias-server` never talks to the relay and never holds the identity
key. `anthias-webrtc` never reads the database.

### 10.3 Networking

Anthias services use Docker bridge networking, never `network_mode: host`.

**Ports.** `anthias-webrtc` binds its ICE sockets only in
**40000–40049/udp**, published on the host with the same port numbers.

- Each peer connection takes the lowest free port.
- Closing the connection frees the port. That was verified: four
  sessions one after another in one process each got port 40000.
- The host firewall must allow inbound UDP on that range from the LAN.

**Supported screens per controller: 40.** The 10 spare ports cover
reconnects that overlap with old sessions still closing.

- A 41st claim is refused with `capacity`.
- When no port is free, the session reports `capacity` and retries with
  the normal session backoff.
- Release gate [G2](#15-release-gates) confirms this at full load.

**Advertised candidates.** The host agent publishes the host's addresses
to Redis as `ip_addresses` (ready when `ip_addresses_ready` is `true`).

- `anthias-webrtc` puts the LAN **IPv4** addresses from that list into its
  host candidates, in place of the container address, and keeps the bound
  port.
- It watches the key. When the addresses change, it does an ICE restart on
  every session, with the new addresses.
- IPv6 is out of scope in v1, because Docker's default bridge network is
  IPv4-only.

**The aioice override.** aioice 0.15.1 (under aiortc 1.17.0) always binds
an ephemeral port and advertises the socket's own address.

- `anthias-webrtc` replaces one method, `Connection.get_component_candidates`,
  so that it binds inside the range and advertises the configured
  addresses. It's about 45 lines.
- The override is pinned to that aioice version. The same two options are
  to be offered upstream, about 60 lines with tests.

**Verified** in a container on the default bridge network, with the range
published and the candidates rewritten, against kiosk Chrome 158 on a
public HTTPS origin on the same LAN:

| Check | Result |
|---|---|
| Connection | Opened in 1.1 s with no LNA prompt. The selected pair was the host's LAN address on port 40000. |
| Throughput, 512 MB per run | 36.5 / 34.8 / 38.7 MB/s with 16 / 64 / 256 KiB messages, against 37.8 / 37.8 / 40.8 MB/s with aiortc on the host. No lost or reordered messages. |
| Without the override | No connection |

The assets volume is mounted read-only in `anthias-webrtc`.

## 11. Failure behaviour

### 11.1 Relay outage and data loss

- **Sessions that are already up keep working without the relay:** sync,
  commands and health, not just playback.
- **What does need the relay:** new pairings, new sessions (after a reload,
  a broken path or an address change), and revocations. Those wait, and
  retry with jitter once the relay is back.
- **A binding is restored only with fresh consent from both peers.**
  This applies when either side finds its binding missing (lost relay
  storage, an expiry) or in conflict. Each side:
  1. calls `POST /v1/pairings/restore/challenge` for the triple
     (`pairing_id`, `tv_id`, `controller_id`), and gets the shared
     `nonce`;
  2. **consents only if it still holds a live, verified pin** for that
     `pairing_id`. A controller that removed the screen never consents;
  3. consents by signing:

     ```text
     "anthias-restore-v1" 0x00 nonce 0x00 pairing_id 0x00 tv_id 0x00 controller_id
     ```

  4. sends that to `POST /v1/pairings/restore`. The REST signature proves
     the key is live as well.

  The relay recreates the binding **only once both consents for the same
  nonce have arrived**, within 10 minutes. And only if:
  - there's no revocation tombstone for that `pairing_id`;
  - the TV has no current binding, or its current binding has the same
    `pairing_id`.

  **It never overwrites a different current binding** (`409 conflict`).
  An old binding statement on its own is never enough.
- **Losing relay storage is unlikely, but restore still applies.** The
  reference deployment keeps its state in Durable Object SQLite storage,
  which is strongly consistent and has 30-day point-in-time recovery
  ([§14.1](#141-the-relay-cloudflare-workers-and-durable-objects)).
  - The protocol still doesn't depend on that.
  - If a binding goes missing for any reason, verified bindings come back
    only when **both** peers are online and consent, and until then those
    screens can't start new sessions.
  - A binding that had been revoked can't come back, because the side that
    revoked it no longer consents.
  - No pairing is redone and no pin changes.
  - If the nonce cache were lost too, the ±300 s REST replay window would
    reopen until it passed.

### 11.2 Statuses

The controller keeps these statuses separate, and doesn't merge them into
one "offline":

| Status | Meaning |
|---|---|
| *Relay unavailable* | The controller can't reach the relay |
| *TV not connected to relay* | The relay doesn't see the TV (`presence`) |
| *Unreachable on the LAN* | The TV is on the relay, but ICE fails |
| *Browser is blocking LAN access* | ICE fails while the TV reports `lna_permission` as `prompt` or `denied` ([§1.3](#13-browser-support-and-the-local-network-access-risk)) |
| *At capacity* | No free port, or the screen limit is reached |
| *Storage problem* | `storage_full`, storage not persisted, or `media_failed` |
| *Playing*, *Syncing* | From health and acks |

### 11.3 What works offline on the TV

- **The app shell** is served by the service worker once it has been
  loaded at least once.
- **Media** is played from the cache.
- **Web pages and streams** still need the internet.

**Storage:**
- The TV calls `navigator.storage.persist()` at pairing and reports the
  result.
- Storage that isn't persistent shows as a warning (*Storage problem*).
- If the browser evicts the origin, the TV has lost its identity and comes
  back as a new screen ([§9.2](#92-replacing-a-screen)).

## 12. Limits, timers and errors

### Relay errors

```json
{ "error": "<code>", "message": "<human text>", "retry_after_s": 30 }
```

`retry_after_s` comes with 429 only, together with a `Retry-After` header.

| Status | `error` |
|---|---|
| 400 | `bad_request`, `code_malformed`, `bad_statement`, `bad_consent` |
| 401 | `bad_signature` |
| 403 | `not_authorised` |
| 404 | `code_invalid`, `not_paired` |
| 409 | `code_claimed`, `already_paired`, `revoked`, `conflict` |
| 410 | `challenge_expired` |
| 413 | `too_large` |
| 429 | `rate_limited` |
| 503 | `unavailable` |

### Abuse limits

- Limits keyed by IP apply **regardless of the key**: rotating keys
  doesn't reset them.
- IPv4 limits are per address. IPv6 limits are per /64.

| What | Limit |
|---|---|
| `POST /tv/pair` | 10 per minute per IP; at most 50 live lookups per IP; **at most 100,000 live lookups in total** (about 10% of the 2²⁰ lookup space; above that, 503) |
| `POST /claim` | 10 per minute per key and per IP |
| `POST /claim`, all clients together | **At most 1,000 per minute, whatever the outcome.** Above that, 429 for everyone. This cap bounds PAKE attempts across the whole service. |
| Failed claims (`code_invalid`, `code_claimed`, and every `pair_failed` reported by a TV) | 5 per 10 min per key and per IP, then a growing lockout of 1, 2, 4 … up to 60 min |
| Other signed REST calls | 30 per minute per key |
| WebSocket connections that aren't authenticated yet | 10 per minute per IP, enforced **in the Worker, before** the upgrade reaches any Durable Object. Then, in each object: at most **64** sockets waiting to authenticate (4503 above that), each with a 10 s deadline (4408). |
| Authenticated reconnects of identities that have a binding | 120 per minute per IP. That lets a site's 40 TVs plus its controller reconnect together after a relay restart. |
| WebSocket messages | 20 per second, bursts of 50, per socket. Over the limit: `error rate_limited`, then close **4429**. |

**The online guessing bound.**

Taking over a TV means completing a PAKE run with it, which requires its
40-bit secret. SPAKE2 allows one password guess per run and no offline
guessing, so each run succeeds with probability at most **2⁻⁴⁰ ≈ 9.1 ×
10⁻¹³**.

**The guaranteed bound, enforced by each TV, including against a malicious
relay:**
- Each TV accepts at most **48 failed runs in any rolling 24 h**
  ([§3.4](#34-attempt-budget-enforced-by-the-tv)).
- So for any one TV, the chance of a takeover in a day is at most 48 × 2⁻⁴⁰
  ≈ **4.4 × 10⁻¹¹**, whoever runs the attack: the relay, a malicious
  controller holding the lookup, or anyone else.
- For a fleet of `N` TVs, the expected takeovers per day are at most
  `N` × 4.4 × 10⁻¹¹. That's about 4.4 × 10⁻⁶ for 100,000 TVs, i.e. about
  one in 600 years.

**A tighter estimate, assuming an honest relay that enforces the global
claim cap:**
- The cap allows at most 1,000 × 1,440 = **1.44 × 10⁶ attempts a day** for
  the whole service, however many IPs or keys an attacker has.
- That gives 1.44 × 10⁶ × 2⁻⁴⁰ ≈ **1.3 × 10⁻⁶ expected takeovers a day**
  for all TVs together, i.e. about one in 2,100 years.
- **A malicious relay doesn't obey the cap.** For that case only the
  per-TV bound above holds.

**The cost.** An attacker who claims live lookups at random (about 10% of
claims hit one at the cap) can make TVs burn their codes. An operator in
the middle of typing then sees *The TV rejected the code* and types the
new one. Per-IP limits bound targeted harassment, and the global cap
bounds the rest. In the worst case the cap also delays legitimate claims:
a deliberate trade, so that the bound above holds.

### Timers

| Timer | Value |
|---|---|
| Pairing code TTL | 10 min, renewed with 60 s left |
| Code tombstone | 10 min |
| PAKE completion | 2 min from `claimed`, or the code is burned |
| PAKE attempts per code | 1 |
| Cooldown after the *k*-th consecutive failed run | `min(5 s × 2^k, 15 min)` |
| Failed PAKE runs per TV | At most 48 in any rolling 24 h, then *Pairing paused* |
| Restore challenge | 10 min |
| REST `ts` window | ±300 s against `/v1/time`; nonces kept 10 min, durably |
| WebSocket auth deadline | 10 s |
| Wake challenge lifetime | 120 s (monotonic clock); last 4 kept |
| Minimum interval between `wake`s | 5 s |
| WebSocket ping, and dead after | 30 s, and 75 s |
| WebSocket reconnect | 5 s → 300 s, ±20% jitter; first attempt after a relay restart spread over 0–30 s |
| ICE connect timeout | 15 s |
| ICE restart after `disconnected` | 10 s |
| Session retry | 30 s → 15 min |
| `ctl` ping, and dead after | 30 s, and 90 s |
| Health | On change; at most every 10 s, at least every 15 min |
| Download progress ack | At most every 2 s |
| Reset token | 15 min, single use |
| Unused binding expiry | 180 days |

### WebSocket close codes

| Code | Meaning |
|---|---|
| 4400 | Malformed message |
| 4401 | Authentication failed |
| 4408 | No authentication within the deadline |
| 4503 | Too many sockets waiting to authenticate in this object |
| 4302 | Reconnect now; routing changed |
| 4409 | Replaced by a newer socket |
| 4429 | Rate limited |

## 13. Threat model

| Attacker | What they can do | What they can't do |
|---|---|---|
| **The relay** (compromised or malicious) | Drop or delay signalling. Refuse pairings. Delete bindings, which blocks new sessions until both peers consent to a restore. Make one 2⁻⁴⁰ guess per code by running the PAKE itself, after which the code is burned. | Read or change content (none passes through it). Forge envelopes, manifests or revocations. Wipe a verified TV. Redirect the data channel (the DTLS fingerprints are signed). |
| **Someone on the network** | Disrupt LAN reachability | Read the DTLS-encrypted data channel, or impersonate either side |
| **Someone guessing codes, or a malicious controller** | Claim a lookup, and burn that TV's code | Pair without the secret part, which is only ever on the TV's screen ([§12](#12-limits-timers-and-errors)) |
| **Content shown on the TV** (a web-page asset) | Run inside a sandboxed frame | Navigate the top frame, reach `/reset`, or use the TV's key |
| **A compromise of the `web.anthias.io` deployment** (the Anthias-Web repo and its deploy workflow, the Cloudflare account and Pages project, the `_headers` file, or the service worker) | **Everything on every TV:** it runs as the client, so it can use the identity keys and read content | Nothing beyond that. **Treat the hosted client as trusted software:** a strict CSP served as a header, no third-party scripts, pinned dependencies, reviewed releases, and content frames sandboxed. **Deploy access is the Cloudflare account plus the repo's deploy secret** ([§14.2](#142-the-client-cloudflare-pages)): few account members, with 2FA; a `CLOUDFLARE_API_TOKEN` scoped to Pages edit on that one account; the secret held in a protected GitHub environment that only the release branch or tags can use; branch protection with required reviews. |
| **Someone who frames `web.anthias.io`** on another site | Nothing: the browser refuses to render the frame | Use the TV's key or storage: `frame-ancestors 'none'` blocks the frame; if it were ever missing, the app still refuses to start when `window.top !== window.self`, and the frame would get its own storage partition |
| **Someone who can copy the browser profile** | Possibly clone the TV's identity. Non-extractable stops export through the API, not copying the profile. | — The controller shows two TVs presenting the same identity as a conflict. |
| **Someone with access to `anthias-server`** | Instruct `anthias-webrtc` through the internal API | Read the identity key, which lives only in `anthias-webrtc` |

## 14. Reference deployments

### 14.1 The relay: Cloudflare Workers and Durable Objects

The protocol doesn't depend on how the relay is built. This is the
reference deployment:
- **Repo:** `Screenly-Labs/anthias-relay`, written in **TypeScript**.
- **Where it runs:** `relay.anthias.io`, as a Worker route in the
  Cloudflare account that holds the `anthias.io` DNS.
- **Deploys:** its deploy workflow (R2) covers the relay only.

**Objects.** All sockets use the **WebSocket Hibernation API**
(`ctx.acceptWebSocket`), so idle sockets cost no compute.

| Object | Key | Holds | Stored in its SQLite |
|---|---|---|---|
| **Worker** (stateless) | — | Routes REST calls and socket upgrades to the right object. For a TV, it asks that TV's object for its current controller. | — |
| **Controller DO** | `controller_id` | The controller's socket, **and the sockets of every TV bound to it**, verified or still pairing. Forwarding between them is an in-memory lookup within one object. | Its bindings (with statements), revocation tombstones, restore challenges and consents, and the controller key's nonce cache |
| **TV DO** | `tv_id` | The socket of an **unpaired** TV that's waiting for `claimed` | The TV's current-binding pointer (`controller_id`, `pairing_id`), which enforces "never overwrite a different current binding" ([§11.1](#111-relay-outage-and-data-loss)); the TV key's nonce cache |
| **Registry DO** | One fixed name | No sockets | Live lookups, code tombstones, unverified-claimant accounting, the **global caps** (claims per minute, live lookups), and the per-IP and per-key failed-claim limits |

**Why unpaired TVs wait in their own object.** One object can hold at
most 32,768 hibernated sockets, and there can be up to 100,000 unpaired
TVs. So they can't all wait in the registry.

**Flow:**
1. **Unpaired.** The socket goes to the TV's own DO.
2. **Claim.** `POST /v1/claim` reaches the controller DO, which checks the
   nonce and asks the registry. The TV DO records the pointer, sends
   `claimed`, then closes the socket with **4302**.
3. **Pairing.** The TV reconnects, and the Worker, following the pointer,
   routes it to the controller DO. The PAKE and all later signalling stay
   inside that one object.

**Load:**
- An object's soft limit is about 1,000 requests a second. The registry
  sees code renewals (at most about 170 a second for 100,000 unpaired TVs
  renewing every 10 minutes) plus claims, which are capped at 1,000 a
  minute.
- If that ever gets tight, shard the lookups by first symbol. The global
  claim cap then needs a single counter object, or a split budget.

**Sockets that haven't authenticated yet.** The routing hint is untrusted,
so anyone who knows a `controller_id` can open sockets into that
controller's object.
- **Rate-limited before the object:** the Worker applies the per-IP limit
  on unauthenticated connections ([§12](#12-limits-timers-and-errors))
  before it routes an upgrade to any object. A flood never reaches the
  controller's object at all.
- **Bounded in the object:** at most **64** sockets may be waiting to
  authenticate at once. The 65th is closed with **4503**.
- **A deadline:** each waiting socket gets a **10 s** deadline, after which
  it's closed with **4408**. The deadline is a single object alarm for the
  earliest pending socket, not a timer per socket.
- **Kept out of the object's state:**
  - waiting sockets are tagged `pending`;
  - only a successful `auth` retags them with the identity;
  - nothing about them is written to storage;
  - they never receive notices or forwarded envelopes, and never count as
    presence.

  Once the deadline has passed and they're closed, the object can
  hibernate again.

**Keepalive.** `ctx.setWebSocketAutoResponse` answers the exact
`{"t":"ping"}` with `{"t":"pong"}` without waking the object
([§5](#5-relay-websocket-and-the-signalling-envelope)).

**Deploys:**
- Use the default **deferred** code-update strategy. A hibernated object
  takes the new code when it next wakes, and **its sockets stay
  connected**. So there's no fleet-wide socket drop on deploy.
- An object that is still awake when `max_delay` runs out (default
  300 s) is updated by force, and *its* sockets close. Clients handle that
  with the normal jittered reconnect.
- Gradual deployments assign a version per object, which spreads even
  those cases out.
- Changes to the classes themselves (migrations) need a full
  `wrangler deploy`.

**Durability:** Durable Object SQLite storage is strongly consistent, and
Cloudflare offers 30-day point-in-time recovery. The restore flow in
[§11.1](#111-relay-outage-and-data-loss) stays in the protocol anyway.

**Kept apart from the client.** `web.anthias.io` is a separate static site
([§14.2](#142-the-client-cloudflare-pages)), so a relay deploy never touches
the player.

**Repo conventions:**
- TypeScript with **bun**;
- tests in **vitest** with `@cloudflare/vitest-pool-workers`, running in
  the Workers runtime, Durable Objects included;
- a **wrangler deploy** triggered by tags;
- calver, as in the other Screenly-Labs repos.

### 14.2 The client: Cloudflare Pages

`web.anthias.io` is the managed-only build of Anthias Web, on **Cloudflare
Pages**, in the same Cloudflare account as the `anthias.io` DNS and the
relay.
- **Deploy:** by `deploy-cloudflare.yml` in the `Screenly-Labs/Anthias-Web`
  repo, as part of W4. It's the repo's only deploy workflow.
- **Domain:** `web.anthias.io` is the Pages project's custom domain.

**Response headers come from the `_headers` file** in the build output.
Every HTML route gets:

```text
/*
  Content-Security-Policy: default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'self' https://relay.anthias.io wss://relay.anthias.io https://www.google-analytics.com https://o4512299107287040.ingest.us.sentry.io https:; img-src 'self' https: data: blob:; media-src 'self' https: blob:; frame-src https:; worker-src 'self'; style-src 'self'; font-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
  X-Content-Type-Options: nosniff
  Referrer-Policy: no-referrer
  Permissions-Policy: camera=(), microphone=(), geolocation=()
```

**What's in the policy, and why:**
- **`frame-ancestors 'none'`** is the primary control against framing
  ([§9.3](#93-reset-on-the-tv)). The `window.top` check in the app stays,
  as defence in depth.
- **`'wasm-unsafe-eval'`** is needed to compile the SPAKE2 WebAssembly
  ([§3.3](#33-the-pake-spake2)). It allows WebAssembly, not JavaScript
  `eval`.
- **`connect-src`** names the relay, Google Analytics' Measurement
  Protocol endpoint, and the Sentry ingest host. It also allows `https:`,
  only because `hls.js` fetches HLS streams from hosts the operator
  chooses. If stream playback moves into a sandboxed content frame, drop
  `https:`; the named hosts keep working. Exfiltration would first need
  script execution, which `script-src 'self'` prevents.
- **`frame-src https:`** is for web-page and app assets. They load in
  frames sandboxed **without** `allow-top-navigation` or
  `allow-same-origin`.
- **`report-to`** may be added later for CSP violation reports. It isn't
  required in v1.

**A `<meta>` copy as a fallback.** The same policy, minus
`frame-ancestors` (which a `<meta>` CSP ignores), is also a `<meta
http-equiv="Content-Security-Policy">` element: the first thing in
`<head>`, before any script. It still applies if the page is ever served
without the headers, e.g. from a local preview.

**The service worker** gets the header CSP too. It must import nothing
from other origins and use no `eval`.

**No COOP/COEP**, so `SharedArrayBuffer` and high-resolution timers aren't
available. Nothing in this protocol needs them:
- SPAKE2 WASM runs single-threaded;
- OPFS `FileSystemSyncAccessHandle` works in a dedicated worker without
  isolation;
- streaming SHA-256 runs in JS or WASM.

A dependency that needs `SharedArrayBuffer`, such as threaded WASM,
**must not** be added. COOP/COEP could be turned on later through
`_headers` if that ever changes.

**Routes.** The `_redirects` rule `/* /index.html 200` serves the app
for every client route, `/reset` included, with a 200. Static files
match first. Reset parameters stay in the **fragment** (`#token=…`,
`#confirm=…`), which never reaches the server.

**Caching.**
- `_headers` marks `/sw.js` and the web manifest `no-cache`, and the
  content-hashed `/assets/*` as immutable.
- The service worker makes the client work offline
  ([§11.3](#113-what-works-offline-on-the-tv)).
- A new deploy reaches a TV at the service worker's next update check.

**Deploy access** is the Cloudflare account plus the repo's deploy
secret ([§13](#13-threat-model)):
- **Cloudflare account:** few members, with 2FA required.
- **The token:** `CLOUDFLARE_API_TOKEN` is scoped to *Cloudflare Pages:
  Edit* on that one account, and is rotated when someone leaves.
- **Where the token lives:** in a protected GitHub environment that only
  the release branch or tags can use.
- **The repo:** branch protection, with required reviews on that branch.

## 15. Release gates

These must pass before web screens ship. Each one names the work package
that owns it.

| Gate | Owner | Pass criteria |
|---|---|---|
| **G1 Browser matrix** | W5 | **ChromeOS kiosk** and **Chrome stable on Windows** connect with no LNA prompt (or with the policy, if [§1.3](#13-browser-support-and-the-local-network-access-risk) is accepted). A CI job runs the S0 harness against Chrome beta and dev **weekly**, and alerts when WebRTC to the LAN starts needing permission. |
| **G2 Capacity in bridge networking** | C2 | 40 concurrent sessions in the container. Restarting the controller with all 40 connected: all reconnect within 5 min. The 41st screen gets `capacity`, and no port leaks after 1,000 session cycles. |
| **G3 Pi 4 under load** | C2 + W5 | On a Pi 4 **playing 1080p video**, while the UI is in use: measure throughput and CPU, and set the default `rate_limit_bps` from the result. **Player dropped frames no higher than without a transfer.** `ctl` ping round trip p95 **< 1 s** during a transfer. |
| **G4 Relay and network failures** | W5 | Stopping the relay keeps sessions syncing. Restarting it brings all screens back. Changing the controller's IP restores sessions within 2 min. After relay storage is wiped (in staging), every screen whose TV and controller are both online is re-bound by fresh consent, without pairing again. A relay deploy doesn't disconnect hibernated sockets. A removed screen is not re-bound. |
| **G5 Storage and replacement** | W5 | Clearing a TV's site data, then **Replace screen**, restores the playlist. A reload mid-download resumes from the committed length. A full disk keeps the old playlist. |
| **G6 Security behaviour** | C1 + W1 + R1 | **PAKE interop:** python-spake2 0.9 (controller) against the `spake2` crate 0.4 built for WASM in Chrome (TV), with the inputs in §3.3, in CI. Tests for: a wrong secret burns the code after **one** attempt; the **attempt budget** — the cooldown doubles from 10 s up to 15 min, the 49th failure within 24 h is refused with *Pairing paused*, the counter survives a reload, a backwards clock step doesn't shorten the window, a code burned before `msg_B` doesn't count, and a successful pairing or local reset clears it; the secret never appears in relay traffic or logs; a relay key swap (simulated) fails; a replayed `offer`, a stale `neg`, and a replayed `revoke` are rejected; `binding_removed` doesn't wipe; restore without both consents, or over a different current binding, is refused; oversized or expired `part` assemblies are discarded; a flood of unauthenticated sockets carrying a valid `controller_id` is limited in the Worker, capped at 64 per object and closed at 10 s, while that controller's bound TVs stay connected and keep exchanging signalling with no added delay; **against the deployed `web.anthias.io` response**: every HTML route returns the `Content-Security-Policy` header from §14.2, including `frame-ancestors 'none'`, plus `X-Content-Type-Options`, `Referrer-Policy` and `Permissions-Policy`, and `/sw.js` is `no-cache`; an attempt to frame the site is refused by the browser; with the header removed (local preview), the app still does nothing in a frame (it never opens IndexedDB or the relay); `/reset` without the token or prefix does nothing; the built `index.html` carries the `<meta>` fallback CSP as the first element in `<head>`, and the policy blocks an inline script and a connection to a host outside it; the service worker imports nothing from other origins; no dependency uses `SharedArrayBuffer`. |

## 16. Test vectors

Every implementation must reproduce the derived values below, and verify
the signatures. The signatures use deterministic ECDSA (RFC 6979).
WebCrypto signs with a random nonce, so a browser implementation produces
**different** signatures: its tests verify these, and round-trip their
own.

### Keys

Each key is given as a P-256 private scalar `d`.

| | Value |
|---|---|
| TV `d` | `e1cfbd234c19cc8efeddddf54efab52482099d81e308582fffdf736e48f79537` |
| TV `spki` (DER, hex) | `3059301306072a8648ce3d020106082a8648ce3d0301070342000444f480b2e966d88b5be258f52534c22a99abba42d7606321e1061053c1029e4705a8e1499ea5b582c43cdbd56012ba1c54b12cf8ab859441c5a897e5cddb523c` |
| TV `spki` (b64url) | `MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERPSAsulm2Itb4lj1JTTCKpmrukLXYGMh4QYQU8ECnkcFqOFJnqW1gsQ829VgErocVLEs-KuFlEHFqJflzdtSPA` |
| `tv_id` | `774e01b70058d3577013c2ff16265068641351c281942d22f684f18bd1485be3` |
| Controller `d` | `8ca7506b17e5525b3c98bbdbea467192b3f2145d198bf7babca261a6e8d7b464` |
| Controller `spki` (DER, hex) | `3059301306072a8648ce3d020106082a8648ce3d03010703420004abd5ac234891a54caa0831d32277996e7034d9079a85ec16fc1e05d83be5dffb21e5892bd5a365fd1b23a61376302853184bb5beef5905ce8da8f4b17d8c995d` |
| Controller `spki` (b64url) | `MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEq9WsI0iRpUyqCDHTIneZbnA02QeahewW_B4F2Dvl3_sh5Ykr1aNl_RsjphN2MChTGEu1vu9ZBc6NqPSxfYyZXQ` |
| `controller_id` | `ccd6a1c2be86bb0fb1b16e7279f26c429301f51327738359e95d566b95acb345` |

### Pairing codes

| Input | Result |
|---|---|
| Lookup from bytes `00 01 02 03` | `0123` |
| Secret from bytes `04 05 … 0b` | `456789AB` |
| Typed `k7qd-2xp4-hr9t`, `K7QD 2XP4 HR9T` or `k7qd2xp4hr9t` | lookup `K7QD`, secret `2XP4HR9T` |
| Typed `OIL0-1234-5678` | lookup `0110`, secret `12345678` |

### PAKE key confirmation

SPAKE2 itself is randomised, so it's tested by interop (gate
[G6](#15-release-gates)), not by fixed vectors. The layer on top is
deterministic: given `K`, `msg_A` and `msg_B`, these must match exactly.

| Value | |
|---|---|
| `idA` | `anthias-c:ccd6a1c2be86bb0fb1b16e7279f26c429301f51327738359e95d566b95acb345` |
| `idB` | `anthias-tv:774e01b70058d3577013c2ff16265068641351c281942d22f684f18bd1485be3` |
| `pairing_id` | `00112233445566778899aabbccddeeff` |
| `lookup` | `K7QD` |
| `msg_A` (33 bytes, placeholder) | `41000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f` |
| `msg_B` (33 bytes, placeholder) | `42202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f` |
| `K` (placeholder) | `808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f` |
| `T` | `416ac025b1dc4081123365d3e57f9a09eaa4a84ad92e1c653476d4a872a0cb81` |
| Controller `mac` | `212d6dfc091f846e6d7b2b61fdd854bfd49039532468af7cd943e594c9dbde57` |
| TV `mac` | `82543ca5a0917298aa96d2a1ec1c199819df0873a2153829747aeeb2a122b4f3` |

### Binding statement

With `created_at` = `1764583200000`.

- **Signing input (hex):**

  ```text
  616e74686961732d62696e64696e672d7631003030313132323333343435353636373738383939616162626363646465656666003737346530316237303035386433353737303133633266663136323635303638363431333531633238313934326432326636383466313862643134383562653300636364366131633262653836626230666231623136653732373966323663343239333031663531333237373338333539653935643536366239356163623334350031373634353833323030303030
  ```

- `tv_sig` = `Cvxue7Jj5De3wpV8CH9kXuTsj99OqfM3BfJBQMfDB5yVL8Cc76NVRzHdwIEiHiwvUVZyzExpBt55mpylR4Xbjg`
- `controller_sig` = `qHi4nd0FbW8fVHh1xEO9SvfeTWqilf7iKUzzfw8hlqC3GF_-d9pTIsJiTz9i84AhNF6jLEffi64g7L_hxqjjOA`

### Relay request

`POST /v1/claim`, signed by the controller.

- **Body** (exact bytes): `{"lookup":"K7QD"}`. Only the lookup; the secret is never sent.
- `ts` = `1764522000`
- `nonce` = `q8Jz1mM4mYV6m1d3`
- **Signing input (hex):**

  ```text
  616e74686961732d72656c61792d7265712d763100504f5354002f76312f636c61696d00313736343532323030300071384a7a316d4d346d5956366d3164330062383633346362316430666162663432663538366333386563643737613237346266366363343564666435646638656539306134643732343666353836613037
  ```

- `sig` = `3WjpHkLqg6V9fafdubyC3o5mD_GZWpUf984-JhXfOM5EPKMtJUqbXQY8oxz8ftDxCRxdxID6CZPZMFEc2jE6bQ`

### WebSocket authentication

Role `tv`, with `nonce` = `n7TQm0r8bG2cJp5Wf1kXzA`.

- **Signing input (hex):** `616e74686961732d72656c61792d77732d7631007476006e3754516d307238624732634a70355766316b587a41`
- `sig` (TV key) = `AdmG3zfKNJ0nzmJrYwl3hO6wQykgBJkam0XKpac0EF9kpV99fM02e4Lm4SSvj79ASLn3XZReatUYc5UofBQxDQ`

### Envelopes

**Offer**, from the controller to the TV:

| Field | Value |
|---|---|
| `v` | `1` |
| `gen` | `00112233445566778899aabbccddeeff` |
| `kind` | `offer` |
| `session` | `3f1c9a52-6a0e-4d9b-9a53-1f0f2a7e0b11` |
| `neg` | `1` |
| `seq` | `1` |
| `body` (exact bytes) | `{"sdp":"v=0\r\n...","challenge":"Zm9vYmFyYmF6cXV4MTIzNA"}`, where `\r\n` is the JSON escape, as written |

- `sha256(signing input)` = `9006262d1a173516a3ecedfd091bc31ac1222b83ecf7898f70e58bc6b21e52a9`
- `sig` = `UqDJFY_M5iIkUI9tg2MEW6jTpAbd39AQeEhmWtlrFDgRrWtR3LyKxNqPZLN8ed8xcPlRuTzZqVFZ9dNs_5JI8w`

**Revocation**, from the controller to the TV:

- Same `v` and `gen`; `kind` is `revoke`, `session` is empty, `neg` is `0`, `seq` is `1`.
- **Body:** `{"reason":"removed"}`
- `sha256(signing input)` = `761c4119c5d9efdcdd4289e09b14501763c3bc9cc89ae9dcc8db3260bec9de4d`
- `sig` = `C4Tjf-D9hpyFeP5v9ykOq7UiL5L5NyA_yg5f1m9X4cuO8zeTUkkuizAapX7QlNmd1BUhFJLwNLyUHRyePedUCA`

### Restore consent

With `nonce` = `r3Q8v0Zy6kHn2bWq1sXc4A`, for the `pairing_id`, `tv_id` and `controller_id` above.

- **Signing input (hex):**

  ```text
  616e74686961732d726573746f72652d7631007233513876305a79366b486e3262577131735863344100303031313232333334343535363637373838393961616262636364646565666600373734653031623730303538643335373730313363326666313632363530363836343133353163323831393432643232663638346631386264313438356265330063636436613163326265383662623066623162313665373237396632366334323933303166353133323737333833353965393564353636623935616362333435
  ```

- TV `consent_sig` = `yPHhWX36rFd3h0aibijiKcFM_m0dnm4wgCGuO4ccb7L62-Zaftau0WaLqG_GjYjKyQT2W7EZj3dKWt28DRTihg`
- Controller `consent_sig` = `V4D0XOYfakeVJlFBSiqalyuHv4F-dS-aXcr3JcDf3AcjNQV8LWaOqyiDN-Vp3B_pMexsm0PibbAO7zQRvuCpDw`

### Manifest

- **`body`** (exact bytes):

  ```text
  {"v":1,"pairing_id":"00112233445566778899aabbccddeeff","revision":7,"tv_id":"774e01b70058d3577013c2ff16265068641351c281942d22f684f18bd1485be3","assets":[]}
  ```

- `sig` = `CJny91MX9VLS_WM7sb7T-O1tSrLVLD_J54gG0oCfa1lUK3ScuXDMsgW35qsmB5a6z6YK_sjau3KSKWNdy-BhtQ`

### Media frames

For `req` 5, the end of a 65,531-byte file:

| Frame | Hex |
|---|---|
| Last data frame (7-byte payload `anthias` at offset 65,524) | `00000005000000000000fff4616e7468696173` |
| End frame (offset = size = 65,531, empty payload) | `00000005000000000000fffb` |

### Hashes

| Input | SHA-256 |
|---|---|
| `anthias` | `9624b3463d14d30b0d1b5835f1c7900f69439802d1b10963402ed37373f6979c` |
| The empty string | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
