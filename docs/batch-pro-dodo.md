# Batch Pro payment setup

The existing batch converter remains free for five images. Batch Pro is an optional one-time purchase that raises the per-batch count to ten for 30 days. The 20 MB input, 32 MB ZIP, image dimensions, and request rate limits still apply. No payment button appears until the integration is configured and enabled.

## Dodo setup status

- Live brand: `SaveFromNet` (`brnd_0NpI4ufDWP1ZWaJJfvsJ8`), enabled and verified.
- Live one-time product: `SaveFromNet Batch Pro - 30 Days` (`pdt_0NpI4zo1fXThFVN3XHyuU`), $2.99 USD before applicable tax.
- Live webhook: `ep_3KPW9VN7f9r8DRR8vEzJUupiUER` at `https://savefromnet.fun/api/batch-pass/webhook`, subscribed to `payment.succeeded`, `refund.succeeded`, and `dispute.lost`. It is enabled on the live site.
- A live checkout session was created without payment to verify the product and hosted checkout URL. No paid fulfillment has been tested.

Create separate test-mode credentials and a test product if test transactions are needed. Do not reuse the live key in test mode.

## Vercel configuration

Set these as Production environment variables on the Vercel project (`vercel env add NAME production`). Do not put key or signing-secret values in source files or chat messages. The project also needs Redis (Upstash) connected; without it Batch Pro reports itself unavailable.

| Name | Value |
| --- | --- |
| `DODO_API_KEY` | Dodo test or live API key |
| `DODO_BATCH_PRODUCT_ID` | Product ID for that same mode |
| `DODO_WEBHOOK_SECRET` | Signing secret for the configured webhook endpoint |
| `DODO_MODE` | `live` for the configured product and key |
| `BATCH_PASS_ENABLED` | `true` after the backend and hosted checkout checks |

`batch_pass.py` handles checkout, the webhook, status and recovery. The image batch route reads the pass straight from Redis, so there is no signed tier header any more.

## History

- Batch Pro first ran on the Cloudflare Worker with Durable Object storage (container image `4a7b3dc85c2911c846d4362029c08bc86e6113c7`). That storage was not migrated when the site moved to Vercel in December 2026, so passes bought there do not carry over.
- Earlier live checks on Cloudflare: one-image conversion returned a ZIP, six images were rejected at the free limit, checkout created a hosted Dodo session and pending pass cookie, an unsigned webhook was rejected, and a signed no-op probe returned 200.
- A real paid transaction, automatic fulfillment, recovery in another browser, and refund revocation still need an owner-controlled purchase and refund to verify end to end.

The pass is represented by a secure, HttpOnly, first-party cookie. Buyers can reveal and save a recovery code to use the pass in another browser. The code grants access; they should keep it private. Redis retains the order and pass state (`bp:<order id>`) for about 45 days and removes it automatically afterward. Payment confirmation comes only from a verified Dodo webhook. A redirect query string cannot grant access.

Official references: [Dodo checkout sessions](https://docs.dodopayments.com/developer-resources/checkout-session), [Dodo webhook integration](https://docs.dodopayments.com/developer-resources/integration-guide), [Dodo metadata](https://docs.dodopayments.com/api-reference/metadata), [Cloudflare container secrets](https://developers.cloudflare.com/containers/examples/env-vars-and-secrets/).
