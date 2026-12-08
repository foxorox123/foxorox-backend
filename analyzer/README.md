# Foxorox Basic Analyzer

Run as a separate Python web service with repository root directory `analyzer`.

- Build: `pip install -r requirements.txt`
- Start: `uvicorn api:app --host 0.0.0.0 --port "$PORT"`
- Health check: `/health`

Set `FIREBASE_PROJECT_ID`, `FIREBASE_ADMIN_FILE`, `STRIPE_SECRET_KEY`,
`BASIC_PRICE_IDS` (comma-separated), and `FOXOROX_WEB_ORIGIN` (exact HTTPS origin).
The Firebase admin file and Stripe key are deployment secrets. Keep them out of Git.
Use matching Firebase projects and Stripe prices for the chosen environment.

On the corresponding Vercel deployment, set `REACT_APP_ANALYZER_URL` to the analyzer
HTTPS origin. The dashboard then uses the browser analyzer and its Firebase token
for authorization. This configuration is for Basic only.

The prototype supports one US stock per request. It estimates the next session's
absolute opening gap and selected candle direction from completed daily bars.
