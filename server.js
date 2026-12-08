const express = require("express");
const cors = require("cors");
const bodyParser = require("body-parser");
require("dotenv").config();
const admin = require("firebase-admin");

const testKey = process.env.STRIPE_SECRET_KEY || "";
const frontendUrl = new URL(process.env.SANDBOX_FRONTEND_URL);
const firebaseProjectId = process.env.SANDBOX_FIREBASE_PROJECT_ID;
if (!/^(sk|rk)_test_/.test(testKey)) throw new Error("A Stripe test key is required");
if (
  frontendUrl.protocol !== "https:" ||
  frontendUrl.hostname === "foxorox-frontend.vercel.app" ||
  /(^|\.)foxorox\.com$/i.test(frontendUrl.hostname)
) throw new Error("A separate HTTPS sandbox frontend is required");
if (!firebaseProjectId || firebaseProjectId === "foxorox-firebase") {
  throw new Error("A separate Firebase sandbox project is required");
}

const serviceAccount = require("/etc/secrets/firebase-sandbox.json");
if (serviceAccount.project_id !== firebaseProjectId) {
  throw new Error("Firebase credential does not match the sandbox project");
}

admin.initializeApp({ projectId: firebaseProjectId, credential: admin.credential.cert(serviceAccount) });
const firestore = admin.firestore();
const app = express();
const stripe = require("stripe")(testKey, { timeout: 15000, maxNetworkRetries: 0 });

app.use(cors({ origin: frontendUrl.origin, methods: ["GET", "POST"], allowedHeaders: ["Content-Type"] }));
app.use(bodyParser.json());

const priceIds = {
  basic_monthly: process.env.STRIPE_PRICE_BASIC_MONTHLY,
  basic_yearly: process.env.STRIPE_PRICE_BASIC_YEARLY,
  global_monthly: process.env.STRIPE_PRICE_GLOBAL_MONTHLY,
  global_yearly: process.env.STRIPE_PRICE_GLOBAL_YEARLY,
  forex_monthly: process.env.STRIPE_PRICE_FOREX_MONTHLY,
};
if (Object.values(priceIds).some((id) => !/^price_\w+$/.test(id || "")) ||
    new Set(Object.values(priceIds)).size !== Object.keys(priceIds).length) {
  throw new Error("Five distinct Stripe sandbox price IDs are required");
}

app.post("/create-checkout-session", async (req, res) => {
  const { plan, email } = req.body;
  if (!Object.hasOwn(priceIds, plan) || !email)
    return res.status(400).json({ error: "Missing plan or email" });

  const cancel_url = `${frontendUrl.origin}/processing`;

  try {
    const session = await stripe.checkout.sessions.create({
      line_items: [{ price: priceIds[plan], quantity: 1 }],
      mode: "subscription",
      customer_email: email,
      success_url: `${frontendUrl.origin}/processing?session_id={CHECKOUT_SESSION_ID}`,
      cancel_url
    });

    res.json({ session_id: session.id, url: session.url });
  } catch (e) {
    console.error("Stripe error:", e.message);
    res.status(500).json({ error: e.message });
  }
});

app.post("/check-subscription", async (req, res) => {
  const { email, device_id } = req.body;
  if (!email || !device_id)
    return res.status(400).json({ error: "Missing email or device_id" });

  try {
    const customers = await stripe.customers.list({ email, limit: 1 });
    if (!customers.data.length) return res.json({ active: false });

    const customerId = customers.data[0].id;
    const subscriptions = await stripe.subscriptions.list({
      customer: customerId,
      status: "active",
      limit: 1
    });
    if (!subscriptions.data.length) return res.json({ active: false });

    const devicesCollection = firestore.collection("devices");
    const doc = await devicesCollection.doc(email).get();

    if (!doc.exists) {
      await devicesCollection.doc(email).set({
        user_id: "unknown",
        device_id
      });
      console.log("Saved device ID to Firestore for:", email);
    } else if (doc.data().device_id !== device_id) {
      console.log("Unauthorized device for:", email);
      return res.status(403).json({ error: "Unauthorized device" });
    } else {
      await devicesCollection.doc(email).set(
        {
          user_id: doc.data().user_id || "unknown",
          device_id
        },
        { merge: true }
      );
    }

    const priceId = subscriptions.data[0].items.data[0].price.id;
    const plan =
      Object.entries(priceIds).find(([_, val]) => val === priceId)?.[0] ||
      "unknown";

    res.json({ active: true, plan });
  } catch (e) {
    console.error("Check-subscription error:", e.message);
    res.status(500).json({ error: e.message });
  }
});

app.get("/payment-status", async (req, res) => {
  const sessionId = req.query.session_id;

  try {
    if (!/^cs_test_/.test(sessionId || "")) return res.status(400).json({ error: "Invalid test session" });
    const session = await stripe.checkout.sessions.retrieve(sessionId);
    res.json({ status: session.payment_status });
  } catch (err) {
    res.status(500).json({ error: "Nie udało się pobrać sesji" });
  }
});

app.get("/download/:type", async (req, res) => {
  const { email } = req.query;
  const { type } = req.params;

  const downloadPlans = {
    basic: [priceIds.basic_monthly, priceIds.basic_yearly],
    premium: [priceIds.global_monthly, priceIds.global_yearly],
    forex: [priceIds.forex_monthly],
  };
  if (!Object.hasOwn(downloadPlans, type) || !email) {
    return res.status(400).json({ error: "Invalid request" });
  }

  try {
    const customers = await stripe.customers.list({ email, limit: 1 });
    if (!customers.data.length)
      return res.status(403).json({ error: "Customer not found" });

    const customerId = customers.data[0].id;
    const subscriptions = await stripe.subscriptions.list({
      customer: customerId,
      status: "active",
      limit: 1
    });
    if (!subscriptions.data.length)
      return res.status(403).json({ error: "No active subscription" });

    const priceId = subscriptions.data[0].items.data[0].price.id;

    if (!downloadPlans[type].includes(priceId)) {
      return res.status(403).json({ error: "Unauthorized" });
    }
    res.attachment(`foxorox-sandbox-${type}.txt`).send(`Foxorox sandbox: ${type} download authorized.\n`);
  } catch (e) {
    console.error("Download error:", e.message);
    res.status(500).json({ error: "Server error" });
  }
});

app.get("/", (req, res) => res.send("Foxorox backend is running."));

const port = process.env.PORT || 3000;
app.listen(port, () => console.log(`✅ Server running on port ${port}`));
