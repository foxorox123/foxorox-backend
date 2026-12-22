const KEY = "foxorox_amber_aggressive_monthly_v1";
const ORIGIN = "https://foxorox.com";
const isAmberPrice = p => p?.lookup_key === KEY && p.currency === "usd" &&
  p.unit_amount === 79900 && p.recurring?.interval === "month" && p.recurring?.interval_count === 1;
async function amberPrice(stripe) {
  const find = async () => (await stripe.prices.list({ lookup_keys: [KEY], active: true, limit: 10 })).data;
  let prices = await find();
  if (!prices.length) {
    try {
      prices = [await stripe.prices.create({ currency: "usd", unit_amount: 79900,
        recurring: { interval: "month" }, product_data: { name: "Foxorox Amber Aggressive" },
        lookup_key: KEY }, {idempotencyKey: KEY})];
    } catch (error) {
      prices = await find();
      if (!prices.length) throw error;
    }
  }
  if (prices.length !== 1 || !isAmberPrice(prices[0])) throw new Error("Amber price mismatch");
  return prices[0].id;
}
function installAmberBilling(app, auth, stripe) {
  // Idempotently provision the recurring product/price, never a charge.
  let ready = false;
  const provision = async () => { const id = await amberPrice(stripe); ready = true; return id; };
  provision().catch(error => console.error("Amber price provisioning failed", { type: error.type, code: error.code }));
  app.get("/amber-billing-status", async (req, res) => {
    res.set("Cache-Control", "no-store");
    try {
      const price = await provision();
      const item = await stripe.prices.retrieve(price);
      return res.json({ready, livemode:item.livemode === true, currency:"usd", unit_amount:79900, interval:"month", price_id:price});
    } catch { return res.status(503).json({ready:false}); }
  });
  app.post("/amber-checkout", async (req, res) => {
    res.set("Cache-Control", "private, no-store");
    if (req.get("origin") !== ORIGIN) return res.sendStatus(403);
    const token = req.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
    if (!token) return res.sendStatus(401);
    let account;
    try { account = await auth.verifyIdToken(token, true); } catch { return res.sendStatus(401); }
    if (!account.email_verified || !account.email) return res.sendStatus(403);
    try {
      for await (const customer of stripe.customers.list({email: account.email, limit: 20})) {
        for await (const subscription of stripe.subscriptions.list({customer: customer.id, limit: 20})) {
          if (["active","trialing","past_due","unpaid","incomplete"].includes(subscription.status)
            && subscription.items.data.some(({price})=>isAmberPrice(price))) {
            return res.status(409).json({error: "An Amber Aggressive subscription already exists for this account."});
          }
        }
      }
      const price = await provision();
      const session = await stripe.checkout.sessions.create({
        line_items: [{price, quantity: 1}], mode: "subscription", customer_email: account.email,
        success_url: ORIGIN+"/processing?session_id={CHECKOUT_SESSION_ID}", cancel_url: ORIGIN+"/processing"
      }, {idempotencyKey: "amber-checkout-"+account.uid+"-"+Math.floor(Date.now()/3600000)});
      return res.json({session_id: session.id, url: session.url});
    } catch (error) {
      console.error("Amber checkout failed", { type: error.type, code: error.code });
      return res.status(503).json({error: "Amber checkout is unavailable. Try again."});
    }
  });
}
module.exports = {isAmberPrice, amberPrice, installAmberBilling};
