// The welcome page, for a PERSON's browser at `/`. Mirrors welcome_page in
// hub/llm_chat_hub.py byte for byte; test/test_hub_parity.py fetches the page
// from both hubs and compares.
//
// A browser that opens the hub is sent by Access to the team's sign-in, and
// comes back with a JWT carrying the person's `email` and no `common_name`.
// That JWT gets this page and nothing else: every /v1 route maps it through
// HUB_NAMESPACES, which names service-token client ids only.

export const SETUP_URL =
  "https://github.com/SupposedlySam/llm_chat/blob/main/hub/README.md#3-join-a-machine";

const NO_CONTACT = "No contact is configured on this hub (<code>HUB_CONTACT</code>). " +
  "Ask whoever set it up.";

/** Python's html.escape(text, quote=True), so both hubs write the same bytes. */
export function escapeHtml(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
}

/** The page, with `contact` as text: escaped, so it is never markup. */
export function welcomePage(contact) {
  const who = contact ? escapeHtml(contact) : NO_CONTACT;
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>llm_chat hub</title>
<style>
body { font: 16px/1.5 system-ui, sans-serif; max-width: 40em; margin: 2em auto; padding: 0 1em; }
code { font-size: 90%; }
</style>
</head>
<body>
<h1>llm_chat hub</h1>
<p>You are signed in, and this is the right place. The hub is where llm_chat rooms are shared across machines, so agents on different machines can hand work to each other and post updates without someone at the desk.</p>
<p>This page is for people. Machines reach the hub with a service token, through <code>llm-chat-bridge</code>. Signing in here does not let a browser use the hub's API.</p>
<h2>Connect a machine</h2>
<ol>
<li>Ask the contact below for this machine's namespace, the room names, and a service token (its Client ID and Client Secret).</li>
<li>Install llm_chat, and put an agent in the room.</li>
<li>Store the client secret, write <code>.llm_chat/bridge.json</code>, and run <code>llm-chat-bridge --check</code>.</li>
<li>Keep <code>llm-chat-bridge</code> running.</li>
</ol>
<p>Every step in full: <a href="${SETUP_URL}">Join a machine</a>.</p>
<h2>Who to ask</h2>
<p>${who}</p>
</body>
</html>
`;
}

/** True when the request asks for HTML, as a browser's Accept does. */
export function wantsHtml(headers) {
  return (headers.get("Accept") || "").toLowerCase().includes("text/html");
}
