# Google transport — host integration and limits

**The offline suite never allocates compute.** No Google OAuth client, app
signing certificate, refresh token or account is distributed in the source.
The Android target is a Rust library, not a prebuilt APK. A compiled transport
does not prove Google will allow an OAuth scope, SSH, Drive propagation, a
specific GPU, or an allocation for a particular account or region.

## Host responsibilities

* Desktop: use `start_loopback_server(port, state_dir, catalog_json)`.
  Supply your own authorized Google **installed app** client JSON in
  `state_dir/google-oauth-client.json`, or set
  `BETTERCOLAB_GOOGLE_OAUTH_CONFIG`. The JSON has an `installed` object with
  `client_id` and (if issued) `client_secret`. The client ID must end in
  `.apps.googleusercontent.com`. No client grants are borrowed from Google CLI.
  The default opens the system browser for Google consent, binds a separate
  ephemeral IPv4 loopback callback only during login, uses S256 PKCE with
  a random single-use state, and keeps grants **in memory**. Other than Google
  consent there is no browser workflow. The transport does not run desktop
  Python, system SSH, or a notebook.
* Android: call `start_with_platform(port, state_dir, catalog_json, platform)`
  instead. `platform: Arc<dyn transport::OAuthPlatform>` is a native host
  adapter, not a web endpoint. An Android OAuth client must not be treated
  as a desktop loopback client. The default mobile adapter deliberately
  reports unavailable, rather than attempting a disallowed login.
  Use a Google-approved Android client tied to the signed app. Implement
  `uses_native_grants() -> true`, and provide
  `native_grant(interactive)` via Google Identity Services / AuthorizationClient
  for the scopes in `transport::GOOGLE_SCOPES`. A grant contains the access
  token wrapped in `zeroize::Zeroizing<String>` and its remaining lifetime.
  If no exact expiry is exposed, use a conservative short lifetime and renew
  silently. Only the explicit login path requests `interactive=true`.
  The core checks the verified Google identity again on renewal. Return a
  failure if renewal requires UI. Implement `clear_secret` to remove local
  grant caches, and `open_browser` using a system Custom Tab for Google
  Drive consent. Run Android UI callbacks on the UI thread and resolve the
  Rust future asynchronously; never block that thread waiting for itself.
  The API contract is unchanged; no token is delivered through the REST
  interface or a WebView.
* For a platform where your Google OAuth client **explicitly permits** a
  private callback scheme, supply `redirect_uri` (reverse-domain scheme,
  e.g. `com.example.app:/oauth2redirect`), `open_browser` and
  `receive_redirect`. Queue the incoming URI before opening the browser.
  Return the unmodified one-time callback to Rust; the core verifies the
  exact redirect and state and exchanges the code with PKCE. This option
  is not a claim that Google issues custom-scheme grants to every Android app.
* To keep PKCE sessions across launches, implement the three secure storage
  methods `load_secret`, `save_secret`, `clear_secret`. Use OS-backed storage
  such as a Keystore-protected authenticated ciphertext or the platform
  credential manager. The blob is opaque. Never log its contents or write
  plaintext to files. For native grants the Android host handles renewal.
* Keep one server per state directory. Do not expose app-private storage or
  untrusted web content to the loopback control port. Use the correct Android
  INTERNET permission, and host-specific lifecycle / foreground-service support
  for long-running foreground jobs. Call and await `ServerHandle::shutdown`
  before exit. A killed app cannot run an in-process idle timer.
* Android files must use a real writable filesystem directory. To present an
  artifact in a system photo gallery under scoped storage, have the Android
  host import the completed artifact into MediaStore. A content URI is not a
  filesystem path.

## Runtime protocol

The Rust code follows the request shapes of [Google Colab CLI v0.8.1](https://github.com/googlecolab/google-colab-cli/tree/v0.8.1/src/colab_cli)
([runtime](https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/client.py),
[Drive](https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/commands/automation.py),
[SSH](https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/commands/ssh.py)).
The assignment, release and ephemeral Drive credential endpoints are
first-party interfaces used by the CLI, **not a promise of a stable public
API**. Google authorization and positive eligible compute units are required.
No fallback to a free SSH bypass, repeat-POST allocation, or public tunnel.

* Access tokens are sent only to the relevant Google HTTPS endpoints. Runtime
  origin URLs are checked before requests to the instance. Never enable
  HTTP/WebSocket trace logging in production because runtime proxy URLs carry
  temporary credentials. No OAuth refresh token is copied into the VM.
* Drive mounting sends one execute request to the remote kernel and answers
  the matching ephemeral Drive challenge. The private API requires a legacy
  multipart **text field** named `file_id`; no document or notebook is created
  or attached. A confirmation marker and a separate SSH mount check gate success.
* An ephemeral Ed25519 identity is created per assignment. The initial SSH
  host key comes exclusively from a WebPKI-validated, assignment-authenticated
  Google WSS connection and remains pinned across reconnects. SSH transport
  multiplexes command execution, SFTP downloads and private loopback forwarding.
  If a network loss drops an existing inference request, it is not replayed
  automatically: inspect the job and runtime before retrying.
* GPU allocation is not made by the tests. Before live use, provision an
  approved client, a compatible pinned recipe and workflow, obtain the user's
  consent for compute consumption, run one bounded job, confirm the output
  and verify the release response separately.

OAuth references: [Google desktop PKCE](https://developers.google.com/identity/protocols/oauth2/native-app)
and [Google loopback migration guidance](https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration).

### Crash recovery

Before an allocation POST the transport locks the app-private state directory
lease and saves only a random allocation nonce, GPU selection, memory flag
and SHA-256 of the verified subject. No token, redirect URL, SSH identity or
Google endpoint is stored there. After a crash sign in to the **same**
account and issue a disconnect to reconcile and release that exact
assignment. Connect also performs this check before a new request. A wrong
account, an unconfirmed release or a lease locked by another instance blocks
provisioning. Do not delete a lease to suppress such an error. An app that is
not running cannot itself stop metering; verify Google-side state if recovery
is unavailable.

### Local storage operations and outbound network routing

The native core supports an explicit HTTP(S) proxy authority in
`networkProxyUrl` (empty or omitted: reqwest environment/system proxy).
System detection uses HTTP(S)/ALL/NO_PROXY and supported Windows/macOS static proxy settings; do not assume PAC/WPAD or Android Wi-Fi proxy discovery. An explicit HTTP(S) proxy works even without that OS integration. Change it while disconnected. Proxy credentials, paths, query parameters and
fragments are rejected. OAuth HTTPS, assignment and Drive API calls, and both
authenticated Google WebSocket handshakes use the same external client and
verified end-to-end TLS, with no fallback to direct after a proxy failure.
The local REST control port, browser callback and forwarded inference HTTP
do not use it. Browser consent/native identity follows the platform/browser's
own networking configuration.

Weights mirrored with `backupLocal:true` go into `state_dir/models`, never
`localOutputDir`. Full and residual-only cleanup accept catalog-selected
model+variant, never caller-supplied file paths. Local-only returns a local
verification (its file paths are local) and does not populate Drive gate state.
Drive/both require an already-connected and mounted runtime. A failure can
follow a partial filesystem change; re-verify before retry. No space is
estimated from the catalog as if it were an observed successful deletion.
`freedBytes` counts observed file lengths actually unlinked, not an immediate
Drive quota credit. Independent telemetry can lag, and sparse files can occupy
less physical space than their logical byte length.
Runtime cache cleanup retires only in-memory logs/observations and exact
UUID-named, stale runtime tickets, not auth, recovery journals, weights or
outputs. Reset while disconnected preserves the configured output path.
