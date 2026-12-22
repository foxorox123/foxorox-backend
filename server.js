const express = require("express");
const cors = require("cors");
const bodyParser = require("body-parser");
require("dotenv").config();
const admin = require("firebase-admin");

// ✅ Poprawny import secret file (Render wrzuca go do /etc/secrets/)
const serviceAccount = require("/etc/secrets/foxorox-firebase-firebase-adminsdk-fbsvc-07b574d2d6.json");

admin.initializeApp({
  credential: admin.credential.cert(serviceAccount)
});
const firestore = admin.firestore();

const app = express();
const stripe = require("stripe")(process.env.STRIPE_SECRET_KEY);
console.log("🔥 Backend STARTED");

app.use(
  cors({
    origin: [
      "https://foxorox-frontend.vercel.app",
      "https://foxorox.com",
      "https://www.foxorox.com"
    ],
    methods: ["GET", "POST"],
    allowedHeaders: ["Content-Type", "Authorization"]
  })
);
app.use(bodyParser.json());

const priceIds = {
  basic_three_day: "price_1UkRB3J4fqnNjw0FCaa6FsnF",
  premium_three_day: "price_1UkRBPJ4fqnNjw0FktQow9w2",
  basic_monthly: "price_1RiZxFJ4fqnNjw0F5z3SCLsX",
  basic_yearly: "price_1RiZz3J4fqnNjw0FDoBDFnUb",
  global_monthly: "price_1Ria0DJ4fqnNjw0Fiy21BPEq",
  global_yearly: "price_1Ria1PJ4fqnNjw0FxoFy0z6Q",
  forex_monthly: "price_1RwgJMJ4fqnNjw0FyDI9GsiC" // 🆕 FOREX
};

require("./diamond-billing").installDiamondBilling(app, admin.auth(), stripe);
require("./amber-billing").installAmberBilling(app, admin.auth(), stripe);
require("./account-billing").installAccountBilling(app, admin.auth(), stripe, priceIds);

app.post("/create-checkout-session", async (req, res) => {
  const { plan, email, pricingVersion } = req.body;
  if (!Object.hasOwn(priceIds, plan) || !email)
    return res.status(400).json({ error: "Missing plan or email" });
  if (["basic_three_day", "premium_three_day"].includes(plan) && pricingVersion !== "three-day-v2")
    return res.status(409).json({ error: "Pricing has changed. Open the latest Plans page and try again." });

  try {
    const session = await stripe.checkout.sessions.create({
      line_items: [{ price: priceIds[plan], quantity: 1 }],
      mode: "subscription",
      customer_email: email,
      success_url: "https://foxorox.com/processing?session_id={CHECKOUT_SESSION_ID}",
      cancel_url: "https://foxorox.com/processing"
    });

    res.json({ session_id: session.id, url: session.url });
  } catch (e) {
    console.error("Stripe error:", e.message);
    res.status(500).json({ error: e.message });
  }
});

app.post("/check-subscription", async (req, res) => {
  console.log("Received body:", req.body);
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
      ({
        price_1UkIeXJ4fqnNjw0FxQjafCJX: "basic_three_day",
        price_1UkQPwJ4fqnNjw0F5zZQpq7I: "premium_three_day",
      })[priceId] || "unknown";

    res.json({ active: true, plan });
  } catch (e) {
    console.error("Check-subscription error:", e.message);
    res.status(500).json({ error: e.message });
  }
});

app.get("/payment-status", async (req, res) => {
  const sessionId = req.query.session_id;

  try {
    const session = await stripe.checkout.sessions.retrieve(sessionId);
    res.json({ status: session.payment_status });
  } catch (err) {
    res.status(500).json({ error: "Nie udało się pobrać sesji" });
  }
});

app.get("/download/:type", async (req, res) => {
  const { email } = req.query;
  const { type } = req.params;

  const googleDriveFileIds = {
    basic: "1x5sAdSm2arhCudBlAVv64ChvTIZgjIrR",
    premium: "1ILwtqwHZLkSuDPQZXD9tJcz3hGpqPJsO",
    forex: "1Lfus3KFyvhLNbUC9KZwZrC7z9CvBJDI9" // 🆕 FOREX (ID z Google Drive)
  };
  const fileId = googleDriveFileIds[type];
  if (!fileId || !email)
    return res.status(400).json({ error: "Invalid request" });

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

    // Historyczne ID (zostawione jak było)
    const allowedBasic = [
      priceIds.basic_three_day,
      "price_1UkIeXJ4fqnNjw0FxQjafCJX",
      "price_1RXdZUQvveS6IpXvhLVrxK4B",
      "price_1RY3QnQvveS6IpXvZF5cQfW2"
    ];
    const allowedPremium = [
      priceIds.premium_three_day,
      "price_1UkQPwJ4fqnNjw0F5zZQpq7I",
      "price_1RY0pYQvveS6IpXvhyJQEk4Y",
      "price_1RY0cLQvveS6IpXvdkA3BN2D"
    ];
    // 🆕 FOREX
    const allowedForex = [
      "price_1RwgJMJ4fqnNjw0FyDI9GsiC"
    ];

    const isAuthorized =
      (type === "basic" && allowedBasic.includes(priceId)) ||
      (type === "premium" && allowedPremium.includes(priceId)) ||
      (type === "forex" && allowedForex.includes(priceId));

    if (!isAuthorized) return res.status(403).json({ error: "Unauthorized" });

    const downloadUrl = `https://drive.google.com/uc?export=download&id=${fileId}`;
    res.redirect(downloadUrl);
  } catch (e) {
    console.error("Download error:", e.message);
    res.status(500).json({ error: "Server error" });
  }
});

app.get("/", (req, res) => res.send("Foxorox backend is running."));

const port = process.env.PORT || 3000;
app.listen(port, () => console.log(`✅ Server running on port ${port}`));
