const { createHash, randomBytes } = require("node:crypto");

const FRONTEND = "https://foxorox.com";
const STATE_LIFETIME = 10 * 60 * 1000;
const nonce = () => randomBytes(32).toString("base64url");
const digest = (value) => createHash("sha256").update(value).digest("base64url");
const isNonce = (value) => typeof value === "string" && /^[\w-]{43}$/.test(value);

function installXAuth(app, auth, db, env = process.env) {
  const { X_CLIENT_ID, X_CLIENT_SECRET, X_CALLBACK_URL } = env;
  if (!X_CLIENT_ID || !X_CLIENT_SECRET || !X_CALLBACK_URL) return;

  const flows = db.collection("xOAuthFlows");
  const bySubject = db.collection("xOAuthSubjects");
  const byUser = db.collection("xOAuthUsers");

  const authenticatedUser = async (req) => {
    const credential = req.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
    if (!credential) return null;
    try {
      const account = await auth.verifyIdToken(credential, true);
      return account.email_verified ? account.uid : null;
    } catch {
      return null;
    }
  };

  app.post("/auth/x/start", async (req, res) => {
    res.set("Cache-Control", "no-store");
    if (req.get("origin") !== FRONTEND) return res.sendStatus(403);
    const { mode, browserProof } = req.body ?? {};
    if (!["link", "login"].includes(mode) || !isNonce(browserProof)) return res.sendStatus(400);
    try {
      const uid = mode === "link" ? await authenticatedUser(req) : null;
      if (mode === "link" && !uid) return res.sendStatus(401);
      const state = nonce();
      const verifier = nonce();
      await flows.doc(state).create({
        mode, uid, browserProof, verifier, status: "started",
        expiresAt: new Date(Date.now() + STATE_LIFETIME),
      });
      const url = new URL("https://x.com/i/oauth2/authorize");
      url.search = new URLSearchParams({
        response_type: "code", client_id: X_CLIENT_ID, redirect_uri: X_CALLBACK_URL,
        scope: "tweet.read users.read", state,
        code_challenge: digest(verifier), code_challenge_method: "S256",
      }).toString().replace(/\+/g, "%20");
      console.info("X OAuth start:", mode);
      return res.json({ url: url.href });
    } catch {
      return res.sendStatus(503);
    }
  });

  app.get("/auth/x/callback", async (req, res) => {
    res.set({ "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" });
    const { state, code, error } = req.query;
    console.info("X OAuth callback:", error ? "provider rejected" : code ? "code received" : "missing code");
    if (!isNonce(state)) return res.redirect(303, `${FRONTEND}/login?x_error=failed`);
    const ref = flows.doc(state);
    let flow;
    const returnTo = () => `${FRONTEND}/${flow?.mode === "link" ? "dashboard" : "login"}`;
    try {
      flow = await db.runTransaction(async (tx) => {
        const data = (await tx.get(ref)).data();
        if (!data || data.status !== "started" || data.expiresAt.toMillis() <= Date.now()) return null;
        tx.update(ref, { status: "exchanging" });
        return data;
      });
      if (!flow || typeof code !== "string" || code.length > 512) {
        return res.redirect(303, `${returnTo()}?x_error=${error === "access_denied" ? "denied" : "failed"}`);
      }
      const basic = Buffer.from(`${X_CLIENT_ID}:${X_CLIENT_SECRET}`).toString("base64");
      const tokenResponse = await fetch("https://api.x.com/2/oauth2/token", {
        method: "POST",
        headers: { Authorization: `Basic ${basic}`, "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          code, grant_type: "authorization_code", redirect_uri: X_CALLBACK_URL,
          code_verifier: flow.verifier, client_id: X_CLIENT_ID,
        }),
        signal: AbortSignal.timeout(10000),
      });
      if (!tokenResponse.ok) {
        console.info("X OAuth token exchange status:", tokenResponse.status);
        throw new Error("X token exchange failed");
      }
      const { access_token: accessToken } = await tokenResponse.json();
      if (typeof accessToken !== "string" || !accessToken) throw new Error("X token missing");
      const response = await fetch("https://api.x.com/2/users/me", {
        headers: { Authorization: `Bearer ${accessToken}` },
        signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) {
        console.info("X OAuth account lookup status:", response.status);
        throw new Error("X user lookup failed");
      }
      const { data } = await response.json();
      if (typeof data?.id !== "string" || !/^\d{1,32}$/.test(data.id)) throw new Error("X user ID invalid");
      await ref.update({ subject: data.id, verifier: null, status: "ready" });
      console.info("X OAuth callback complete:", flow.mode);
      return res.redirect(303, `${returnTo()}?x_flow=${state}`);
    } catch {
      if (flow) await ref.delete().catch(() => {});
      return res.redirect(303, `${returnTo()}?x_error=failed`);
    }
  });

  app.post("/auth/x/finish", async (req, res) => {
    res.set("Cache-Control", "no-store");
    if (req.get("origin") !== FRONTEND) return res.sendStatus(403);
    const { state, verifier } = req.body ?? {};
    if (!isNonce(state) || !isNonce(verifier)) return res.sendStatus(400);
    const ref = flows.doc(state);
    try {
      const caller = await authenticatedUser(req);
      const result = await db.runTransaction(async (tx) => {
        const flow = (await tx.get(ref)).data();
        if (!flow || flow.status !== "ready" || flow.expiresAt.toMillis() <= Date.now() ||
            flow.browserProof !== digest(verifier)) return null;
        if (flow.mode === "link" && caller !== flow.uid) return null;

        const subjectRef = bySubject.doc(flow.subject);
        const subject = (await tx.get(subjectRef)).data();
        if (flow.mode === "link") {
          const userRef = byUser.doc(flow.uid);
          const user = (await tx.get(userRef)).data();
          if ((subject && subject.uid !== flow.uid) || (user && user.subject !== flow.subject)) {
            tx.delete(ref);
            return { conflict: true };
          }
          if (!subject) tx.create(subjectRef, { uid: flow.uid });
          if (!user) tx.create(userRef, { subject: flow.subject });
        }
        tx.delete(ref);
        return flow.mode === "link" ? { linked: true } : { uid: subject?.uid };
      });
      if (!result) return res.status(403).json({ error: "This sign-in attempt expired or could not be verified." });
      if (result.conflict) return res.status(409).json({ error: "This X account or Foxorox account is already linked." });
      if (result.linked) return res.json({ linked: true });
      if (!result.uid) return res.status(404).json({ error: "First sign in with your existing Foxorox method and link X in the dashboard." });
      const user = await auth.getUser(result.uid);
      if (user.disabled || !user.emailVerified) return res.sendStatus(403);
      return res.json({ token: await auth.createCustomToken(user.uid) });
    } catch {
      return res.sendStatus(503);
    }
  });
}

module.exports = { installXAuth };
