# Site Registration Contract

The browser site creates/edits stations with the authenticated owner's wallet.
Studio is an untrusted local provider process: it receives only a station ID
and a revocable publish token, never a wallet key or site session cookie.

The site exposes the contract under `/api/dj/v1`:

- `POST /stations` creates an owned station and returns the publish token once.
- `POST /stations/:id/heartbeat` verifies the token and refreshes presence.
- `GET /stations/:id/publisher-sessions` lets Studio poll for listener offers.
- `POST /stations/:id/publisher-sessions/:session/answer` returns the answer to
  the listener through the site signaling store.
- `POST /stations/:id/publisher-sessions/:session/fail` reports failed
  negotiation.

The token uses the `fdj_` prefix and is sent as an HTTP Bearer credential. The
site stores only its hash. Studio stores the raw token in the OS credential
store keyed by station ID; it is omitted from the settings file and status
responses. Rotating a token in the site invalidates all Studio copies of the
previous token.

Station creation and token rotation require normal site wallet authentication.
The Studio's local API is loopback-only and does not create site accounts or
stations on a user's behalf. A successful publisher heartbeat indicates that
the directory accepted presence and the WebRTC publisher is ready; it does not
guarantee a direct ICE path to every listener network.
