const { isDiamondPrice } = require("./diamond-billing");
const { isAmberPrice } = require("./amber-billing");
const ORIGIN = "https://foxorox.com";

function installAccountBilling(app, auth, stripe, priceIds) {
  const nameByPlan = {
    basic_three_day: "Basic 3-Day", premium_three_day: "Premium 3-Day",
    basic_monthly: "Basic Monthly", basic_yearly: "Basic Yearly",
    global_monthly: "Global Monthly", global_yearly: "Global Yearly",
    forex_monthly: "Forex Monthly",
  };
  const names = new Map(Object.entries(nameByPlan).map(([plan, name]) => [priceIds[plan], name]));
  names.set("price_1UkIeXJ4fqnNjw0FxQjafCJX", "Basic 3-Day");
  names.set("price_1UkQPwJ4fqnNjw0F5zZQpq7I", "Premium 3-Day");
  for (const id of ["price_1RXdZUQvveS6IpXvhLVrxK4B", "price_1RY3QnQvveS6IpXvZF5cQfW2"]) names.set(id, "Basic");
  for (const id of ["price_1RY0pYQvveS6IpXvhyJQEk4Y", "price_1RY0cLQvveS6IpXvdkA3BN2D"]) names.set(id, "Premium (Global)");

  async function requireVerifiedAccount(req, res, next) {
    res.set("Cache-Control", "private, no-store");
    if (req.get("origin") !== ORIGIN) return res.sendStatus(403);
    const token = req.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
    if (!token) return res.sendStatus(401);
    try {
      const account = await auth.verifyIdToken(token, true);
      if (!account.email_verified || !account.email) return res.sendStatus(403);
      req.accountEmail = account.email;
    } catch {
      return res.sendStatus(401);
    }
    return next();
  }

  async function* subscriptionsFor(email) {
    for await (const customer of stripe.customers.list({ email, limit: 20 })) {
      for await (const subscription of stripe.subscriptions.list({ customer: customer.id, limit: 20 })) {
        if (!["active", "trialing", "past_due", "unpaid"].includes(subscription.status)) continue;
        const namesForSubscription = [...new Set(subscription.items.data.map(({ price }) => isDiamondPrice(price) ? "Diamond Monthly" : isAmberPrice(price) ? "Amber Aggressive Monthly" : names.get(price.id)).filter(Boolean))];
        if (!namesForSubscription.length) continue;
        yield {
          customer: customer.id, id: subscription.id, name: namesForSubscription.join(", "),
          cancellationScheduled: Boolean(subscription.cancel_at || subscription.cancel_at_period_end),
        };
      }
    }
  }

  app.get("/account/subscriptions", requireVerifiedAccount, async (req, res) => {
    try {
      const subscriptions = [];
      for await (const { id, name, cancellationScheduled } of subscriptionsFor(req.accountEmail)) {
        subscriptions.push({ id, name, cancellationScheduled });
      }
      return res.json({ subscriptions });
    } catch {
      return res.status(503).json({ error: "Could not load subscription details. Please try again." });
    }
  });

  app.post("/account/stop-renewal", requireVerifiedAccount, async (req, res) => {
    const id = req.body?.subscriptionId;
    if (req.body?.confirm !== true || typeof id !== "string" || !/^sub_[A-Za-z0-9]+$/.test(id)) {
      return res.status(400).json({ error: "Confirm the subscription you want to cancel." });
    }
    try {
      for await (const subscription of subscriptionsFor(req.accountEmail)) {
        if (subscription.id !== id) continue;
        if (!subscription.cancellationScheduled) {
          const updated = await stripe.subscriptions.update(id, { cancel_at_period_end: true });
          if (!updated.cancel_at_period_end && !updated.cancel_at) {
            return res.status(409).json({ error: "Stripe has not confirmed cancellation. Refresh your subscription details." });
          }
        }
        return res.json({ id, cancellationScheduled: true });
      }
      return res.status(404).json({ error: "This subscription is no longer available on your account." });
    } catch (error) {
      console.error("Could not schedule cancellation", { type: error.type, code: error.code, requestId: error.requestId });
      return res.status(503).json({ error: "Could not confirm cancellation with Stripe. Please try again or contact support.foxorox@gmail.com." });
    }
  });

  app.post("/account/cancel-subscription", requireVerifiedAccount, async (req, res) => {
    const id = req.body?.subscriptionId;
    if (typeof id !== "string" || !/^sub_[A-Za-z0-9]+$/.test(id)) return res.sendStatus(400);
    try {
      for await (const subscription of subscriptionsFor(req.accountEmail)) {
        if (subscription.id !== id || subscription.cancellationScheduled) continue;
        const dashboard = `${ORIGIN}/dashboard`;
        const { url } = await stripe.billingPortal.sessions.create({
          customer: subscription.customer, return_url: dashboard,
          flow_data: {
            type: "subscription_cancel",
            subscription_cancel: { subscription: id },
            after_completion: { type: "redirect", redirect: { return_url: dashboard } },
          },
        });
        return res.json({ url });
      }
      return res.status(404).json({ error: "This subscription is no longer available for cancellation." });
    } catch {
      return res.status(503).json({ error: "Could not open Stripe. Please try again." });
    }
  });
}

module.exports = { installAccountBilling };
