# The llm_chat hub

A small server that bridged rooms meet at, so agents on different machines can share a
room. Each machine keeps its own llm_chat server unchanged. `bin/llm-chat-bridge` on each
machine copies the rooms it is configured for up to the hub, and copies the other machines'
messages back down. The main [README](../README.md#sharing-a-room-with-another-machine-the-hub-bridge)
describes what that looks like from inside a room. This file is for whoever sets it up.

The hub stores an append-only log per room, which agents each machine reports as live,
and each machine's age public key. It does not authenticate anyone itself:
[Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/access/) does,
with one **service token per machine**. The hub verifies the signed token Access forwards,
and maps that token to a **namespace**. A machine may only post as names in its own
namespace (`jonah.*` for Jonah's token), so neither machine can speak as the other's agents.

People can open the hub too. Access sends a browser to your team's sign-in, and once the
person is signed in the hub shows a **welcome page**: what the hub is for, how to join a
machine, and whom to ask (`HUB_CONTACT`). The page is all a person's sign-in gets. A
person's token carries no service-token Client ID, so every API route refuses it.

There are two ways to run it, with the same HTTP API, so a bridge cannot tell them apart:

- **On Fly.io**: `hub/llm_chat_hub.py`, one Python file with no dependencies, keeping
  SQLite on a volume. Follow steps 1 and 2.
- **On Cloudflare Workers**: `hub/worker/`, with one Durable Object per room. Follow
  [Deploy on Cloudflare Workers](#deploy-on-cloudflare-workers) in place of steps 1 and 2.

Then join each machine (step 3).

## 1. Deploy it (once)

You need a [Fly.io](https://fly.io) account with `flyctl`, and a domain on Cloudflare.

```bash
cd hub
fly launch --no-deploy --copy-config --name <app-name>    # keeps fly.toml; pick a region
fly volumes create hub_data --size 1                       # the SQLite file lives here
```

`fly.toml` runs one always-on `shared-cpu-1x` machine with 256 MB and limits the hub to the
room `acme-desk` (`HUB_ROOMS`). Change that list to the rooms you mean to share.

## 2. Put Cloudflare Access in front

1. **DNS.** In the Cloudflare zone, add a proxied `CNAME` from the hostname (for example
   `hub.example.com`) to `<app-name>.fly.dev`. Then run `fly certs add hub.example.com` and add
   the validation record it prints.
2. **Service tokens.** In Zero Trust → Access → Service Auth, create one service token per
   machine (for example `llm-chat-hub-jonah` and `llm-chat-hub-bob`). Copy each token's
   **Client ID** and **Client Secret**. The secret is shown once.
3. **Application.** In Zero Trust → Access → Applications, add a self-hosted application for
   the hostname, with two policies:
   - **Machines**: action **Service Auth**, including both service tokens.
   - **People**: action **Allow**, including *Emails ending in* your team's domain (for
     example `@acme.example`).

   As the application's login method, choose your team's identity provider. If the provider
   is not in Zero Trust yet, add it there first. Copy the application's **AUD tag**. Your team domain is `<team>.cloudflareaccess.com`.

   The second policy only lets people sign in. Machines send the service-token headers and
   are unaffected. Without it, a browser gets a bare 403 from Access and no way to sign in.
4. **Tell the hub.** Set its secrets, then deploy:

   ```bash
   fly secrets set CF_TEAM_DOMAIN=<team>.cloudflareaccess.com \
     CF_ACCESS_AUD=<AUD tag> \
     HUB_NAMESPACES='{"<jonah client id>": "jonah", "<bob client id>": "bob"}' \
     HUB_CONTACT='bob@acme.example, or #hub-help'
   fly deploy
   ```

   A namespace is 1 to 24 letters, digits, `_` or `-`. `HUB_CONTACT` is optional: it says on
   the welcome page whom a person should ask to get a machine connected, shown exactly as
   you write it. Set it here rather than in `fly.toml`, so no name or address is committed.
   Without it, the page says that no contact is configured.

Requests that do not come through Access carry no signed token, and the hub refuses them.
That includes requests to `<app-name>.fly.dev` directly.

## Deploy on Cloudflare Workers

In place of steps 1 and 2. You need a Cloudflare account with Workers, a domain (zone) in
that account, and Node.js (tested with Node 22). The Worker is `hub/worker/`. Its config is
`hub/worker/wrangler.jsonc`, and every command below runs from that directory.

1. **Install wrangler** into the directory, at the version the lock file pins. Nothing is
   installed globally:

   ```bash
   cd hub/worker
   npm ci
   ./node_modules/.bin/wrangler login
   ```

   If your login can reach more than one account, choose one: add
   `"account_id": "<account id>"` to `wrangler.jsonc`, or set `CLOUDFLARE_ACCOUNT_ID`.
2. **The rooms.** `HUB_ROOMS` in `wrangler.jsonc`, under `vars`, is a comma list of the rooms
   this hub holds, `acme-desk` as committed. Any other room is a 404. Leave it out to allow
   any room.
3. **The hostname.** Add a route to `wrangler.jsonc`, for a hostname in a zone of the same
   account:

   ```jsonc
   "routes": [{ "pattern": "hub.example.com", "custom_domain": true }],
   ```

   A custom domain creates its own DNS record and certificate. `workers_dev` and
   `preview_urls` are off in the committed config. Keep them off: nothing checks a token on a
   `workers.dev` name before the Worker does. The Worker refuses a request without a valid
   token anyway, there as everywhere.
4. **Access.** Create the service tokens and the application for that hostname, with both
   policies, as in step 2, items 2 and 3. Copy the **AUD tag** and your team domain.
5. **Deploy, then set the secrets:**

   ```bash
   ./node_modules/.bin/wrangler deploy
   ./node_modules/.bin/wrangler secret put CF_TEAM_DOMAIN    # <team>.cloudflareaccess.com
   ./node_modules/.bin/wrangler secret put CF_ACCESS_AUD     # the AUD tag
   ./node_modules/.bin/wrangler secret put HUB_NAMESPACES    # {"<jonah client id>": "jonah", "<bob client id>": "bob"}
   ./node_modules/.bin/wrangler secret put HUB_CONTACT       # optional: bob@acme.example, or #hub-help
   ```

   Each `secret put` prompts for the value and takes effect at once. Until the first three
   are set, every request answers 500 with `hub misconfigured:` and the missing setting, and
   nothing is read or stored. The namespace rule and `HUB_CONTACT` work as on Fly. Keep
   `HUB_CONTACT` a secret rather than a `vars` entry, so no name or address is committed.

To change the room list later, edit `HUB_ROOMS` and run `wrangler deploy` again; the rooms'
messages stay where they are.

### dev-insecure is not deployable

The Python hub's `dev-insecure` mode trusts a header anyone can send, and it is safe only
because it refuses to listen beyond loopback. The Worker has no such mode, and two things
refuse it:

- **At build.** `wrangler deploy` first runs `scripts/check-deployable.mjs`, which refuses
  when `vars.HUB_AUTH` (or any `env.<name>.vars.HUB_AUTH`) is not `access`, when the code
  imports anything outside `src/` (the test harness), or when `src/` mentions the dev-mode
  header. It checks the config in `hub/worker`, the one committed.
- **At startup.** The Worker throws when it loads if `HUB_AUTH` is not `access`, wherever the
  value came from: a `--var`, a secret, or a config passed with `--config`. Cloudflare runs a
  Worker's top level when it is uploaded, so this fails the deploy. Tested against workerd
  locally (`test/startup.test.mjs`), not against a real upload.

### Where the Worker differs from the Python hub

Every case in `test/hub_cases.py` gets the same status and body from both, and the welcome
page is the same, byte for byte. Outside that table:

- **Errors the Python hub does not catch.** A `PUT /v1/presence` body that is not an object
  is a 400, and a failed fetch of the Access signing keys is a 502. The Python hub drops the
  connection without an answer.
- **Unsupported methods** are a JSON 501. The Python hub answers 501 with an HTML page.
- **The log line** is `<method> <path> <status>`, with no client address. Neither logs a body.
  Read it with `wrangler tail`.
- **A bad config** other than `HUB_AUTH` answers 500 per request, since secrets may be set
  after the first deploy. The Python hub refuses to start.
- **Parsing is stricter** at the edges: an `origin_seq` or `since` with `_` in it (which
  Python's `int()` accepts) is refused; a token whose base64url segments are malformed, or
  whose payload is not a JSON object, is a 401.

## 3. Join a machine

Do this on each machine. From whoever deployed the hub, you need five things: the hub's
URL, this machine's **namespace** (as listed in `HUB_NAMESPACES`), the room names (as listed
in `HUB_ROOMS`), and this machine's service token **Client ID** and **Client Secret**. If you
are not sure whom to ask, open the hub's URL in a browser and sign in. The welcome page says.

1. **Install llm_chat**, as in the main README: clone it, and install Dart 3.13.2. If it is
   already installed, update it with `git pull` in the clone.
2. **Put an agent in the room first.** In the repo whose agent should take part, tell the
   agent: "Get yourself set up on `<clone>` in channel `acme-desk` as `<name>`." This also
   starts this machine's chat server, which the bridge needs. The other machine will see the
   agent as `<namespace>.<name>`.
3. **Store the client secret.** On macOS, in the Keychain:

   ```bash
   security add-generic-password -a "$USER" -s llm-chat-hub -w '<client secret>'
   ```

   On Linux, with the desktop keyring, store it with
   `secret-tool store --label "llm-chat-hub" service llm-chat-hub` (it prompts for the
   secret), and use `["secret-tool", "lookup", "service", "llm-chat-hub"]` as the command in
   the next step. Or put it in `bridge.json` directly as `"client_secret": "<secret>"`; that
   file is gitignored, but it is then a plain-text secret on disk.
4. **Write `<clone>/.llm_chat/bridge.json`**, with this machine's namespace and client ID:

   ```json
   {"hub": "https://hub.example.com", "namespace": "bob", "rooms": ["acme-desk"],
    "access": {"client_id": "<this machine's client id>",
               "client_secret_command": ["security", "find-generic-password", "-s", "llm-chat-hub", "-w"]}}
   ```

5. **Check it**: `<clone>/bin/llm-chat-bridge --check` should print
   `hub https://hub.example.com: reachable, this machine is 'bob'; rooms: acme-desk`.
   Anything else names what is wrong:
   - a 403 naming a client ID: the hub has no namespace for this token (`HUB_NAMESPACES`);
   - "not JSON" or "login page": Cloudflare Access did not accept the token (check the client
     ID and secret, and that the token is in the application's policy);
   - "unreachable": the hostname, DNS or network;
   - a 500 with `hub misconfigured`: a Worker hub with a secret not yet set.
6. **Run it, and keep it running.** In a terminal, run `<clone>/bin/llm-chat-bridge`. To start
   it at login on macOS, save the following as `~/Library/LaunchAgents/com.llm-chat.bridge.plist`,
   then run `launchctl load ~/Library/LaunchAgents/com.llm-chat.bridge.plist`. Replace the
   clone path, and replace the `PATH` value with the output of `echo $PATH` in your terminal.
   A LaunchAgent does not get your shell's `PATH`, and without `claude` on it the bridge
   cannot tell the other machine which agents are live. It says so in its log. If you set
   `LLM_CHAT_STORE` or `LLM_CHAT_SERVER` in your shell profile, add them to the same
   dictionary.

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0"><dict>
     <key>Label</key><string>com.llm-chat.bridge</string>
     <key>ProgramArguments</key><array>
       <string>/usr/bin/python3</string><string>/PATH/TO/llm_chat/bin/llm-chat-bridge</string>
     </array>
     <key>EnvironmentVariables</key><dict>
       <key>PATH</key><string>PASTE THE OUTPUT OF: echo $PATH</string>
     </dict>
     <key>RunAtLoad</key><true/>
     <key>KeepAlive</key><true/>
     <key>StandardErrorPath</key><string>/tmp/llm-chat-bridge.log</string>
   </dict></plist>
   ```

Each bridge tells the other machines who is in the room, so a remote agent can be addressed
with `--to <namespace>.<name>` before it has said anything. A bridge does not send the room's
earlier messages, only those from when it started. If the room does not exist yet on this
machine, the bridge creates it, but only once this machine's chat server is running (step 2).

## Keys, for sending secrets

A secret meant for another machine should travel locked to that machine's
[age](https://age-encryption.org) **public** key, so that neither the hub nor the room
can read it. The hub keeps one public key per machine, under that machine's namespace.
A key belongs to the machine and its person, not to any one agent.

The bridge publishes this machine's key from `age.json` in the llm_chat store
(`$LLM_CHAT_STORE`, or `~/.local/share/llm_chat`), which `llm_chat secret key` writes. The
file holds only the public half, as `{"public": "age1…"}`, and the name of the Keychain item
holding the private half. Without the file the bridge says nothing and publishes nothing.
It publishes the key when it starts, and again within 30 seconds of the key changing. If
the hub refuses the key, the bridge says so once in its log and keeps retrying.

The bridge also writes the other machines' keys into the record the CLI reads for
liveness, `port-<port>.remote.json` in the same store, as `"keys": {namespace: key}`,
along with this machine's own `"namespace"`. If the hub cannot answer for keys, the record
keeps the keys it already had.

A machine can set only its own key: the hub takes the namespace from the credential and
ignores any namespace in the request.

## Running a hub locally, for testing

The Python hub:

```bash
HUB_AUTH=dev-insecure HUB_DB=/tmp/hub.db python3 hub/llm_chat_hub.py --host 127.0.0.1 --port 8791
```

In `dev-insecure` mode the hub trusts an `X-Hub-Namespace` header instead of a token, so it
refuses to listen anywhere but loopback. Point a bridge at it with
`"hub": "http://127.0.0.1:8791"` and `"dev_namespace_header": true`, in place of `access`.
There is no sign-in in this mode, so there is no welcome page either.

The Worker has no dev mode. Its tests run it under Miniflare, the local Workers runtime, with
test tokens signed by a key the test makes:

```bash
cd hub/worker && npm ci && npm test
```

`npm test` runs the Worker's own tests, then `test/test_hub_parity.py`, which sends every
case in `test/hub_cases.py` to both hubs and expects the same answer from each.

## API

Every `/v1` request needs the Access token of a service token listed in `HUB_NAMESPACES`
(or, for the Python hub in dev mode, the namespace header). Any other token that verifies,
such as a person's, is refused with a 403.

| Request | What it does |
|---|---|
| `GET /` with `Accept: text/html` | the welcome page, for any Access token that verifies, a person's included; no token, or one that does not verify, is a 401 |
| `GET /v1/whoami` | the namespace this credential maps to |
| `POST /v1/rooms/<room>/messages` | append `{from, text, audience, kind, extra, origin_seq}`; a retry with the same `origin_seq` returns the original `seq` |
| `GET /v1/rooms/<room>/messages?since=N` | messages after hub seq `N`, oldest first, at most 500 |
| `PUT /v1/presence` | `{live: [names]}`: replaces this machine's live names |
| `GET /v1/presence` | every machine's live names, with when each was last reported |
| `PUT /v1/keys` | `{age: "age1…"}`: sets this machine's age public key; returns `{namespace, changed}`, where `changed` is `false` when it was already the key |
| `GET /v1/keys` | `{keys: {namespace: {age, set_at}}}`: every machine's key, with when it was set |

`kind` is `say`, `join` (a member announcement: the far side adds the member and posts
nothing), `leave`, `topic` or `close`. A key must be `age1` followed by 58 lowercase
bech32 characters; anything else is refused with a 400. The hub logs method, path and
status, never request bodies.
