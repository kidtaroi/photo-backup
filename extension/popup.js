// Sends the Google oauth_token cookie to the local Photo Backup app.
//
// Why an extension: the token is an HttpOnly session cookie, so page scripts
// cannot read it and Firefox does not write session cookies to disk. Code
// running inside the browser with the "cookies" permission is the only place
// that can see it without the user copying it by hand.

const api = typeof browser !== "undefined" ? browser : chrome;
const PORT = 8767;
const COOKIE_URL = "https://accounts.google.com/";
const COOKIE_NAME = "oauth_token";

const statusEl = document.getElementById("status");
const sendButton = document.getElementById("send");

function setStatus(text, kind) {
  statusEl.textContent = text;
  statusEl.className = kind || "";
}

async function getNonce() {
  const response = await fetch(`http://127.0.0.1:${PORT}/nonce`);
  if (!response.ok) {
    throw new Error(`app returned ${response.status}`);
  }
  const data = await response.json();
  if (!data.nonce) {
    throw new Error("app did not send a nonce");
  }
  return data.nonce;
}

async function readToken() {
  try {
    const cookie = await api.cookies.get({ url: COOKIE_URL, name: COOKIE_NAME });
    return cookie ? cookie.value : null;
  } catch (error) {
    // Firefox rejects some lookups when the cookie was not created by a
    // first-party visit; report it rather than failing silently.
    throw new Error(`could not read the cookie (${error.message})`);
  }
}

async function sendToken() {
  sendButton.disabled = true;
  setStatus("Reading the Google token...");
  try {
    const token = await readToken();
    if (!token) {
      setStatus(
        "No oauth_token cookie yet. In the other tab, sign in to Google and click \"I agree\", then try again.",
        "err"
      );
      sendButton.disabled = false;
      return;
    }

    const nonce = await getNonce();
    const response = await fetch(`http://127.0.0.1:${PORT}/token`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nonce, token })
    });

    if (response.ok) {
      setStatus("Sent. Go back to the Photo Backup window — you are signed in.", "ok");
    } else {
      const data = await response.json().catch(() => ({}));
      setStatus(`Photo Backup rejected it (${data.error || response.status}).`, "err");
      sendButton.disabled = false;
    }
  } catch (error) {
    setStatus(
      `Could not reach Photo Backup on port ${PORT}. Is the app open and waiting for sign-in? (${error.message})`,
      "err"
    );
    sendButton.disabled = false;
  }
}

async function init() {
  try {
    await getNonce();
  } catch (error) {
    setStatus(
      `Photo Backup is not waiting (${error.message}). Click "Sign in with Google" in the app first.`,
      "err"
    );
    return;
  }

  setStatus("Photo Backup is waiting. Reading your Google token...", "ok");

  let token = null;
  try {
    token = await readToken();
  } catch (error) {
    setStatus(error.message, "err");
    sendButton.disabled = false;
    return;
  }

  if (!token) {
    setStatus(
      "No oauth_token cookie yet. In the other tab, sign in to Google and click \"I agree\", then reopen this popup.",
      "err"
    );
    sendButton.disabled = false;
    return;
  }

  // Auto-send: the user already clicked the extension, so do not make them
  // click a second button.
  sendButton.disabled = true;
  await sendToken();
}

sendButton.addEventListener("click", sendToken);
init();
