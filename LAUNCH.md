# Eagle Load Board: public launch sheet (listing-only, no broker authority)

Prepared Wed Dec 2, 2026 (MST, UTC-7). **Nothing has been bought, signed up for, deployed or sent.**

## 1. What launches
- `BOARD_MODE=listing_only` (the default). Eagle is a **direct load-listing board, not a freight broker** (49 CFR 371.2).
  - Shippers sign up and post hotshot and partial flatbed loads with their own phone and email, plus an optional target rate.
  - Carriers sign up with company, USDOT/MC, equipment, home base and contact info, then browse open loads and call or email the shipper directly.
  - Eagle never quotes, negotiates, assigns, tenders, issues rate cons, invoices freight or touches freight money. Those routes return 404 in this mode.
- `BOARD_MODE=full_ops` brings back the full dispatch/broker/driver/invoicing app unchanged, for when authority is active.

## 2. Domains (Verisign RDAP, checked Dec 2, 2026 at 8:21 PM MST)
A 404 from RDAP means the name is not registered. A registrar can still flag a name as premium-priced at checkout.

| Domain | Status |
|---|---|
| eaglehotshotloads.com | AVAILABLE (recommended) |
| eagleloadboard.com | AVAILABLE |
| eaglehotshot.com | AVAILABLE |
| eaglehotshotboard.com | AVAILABLE |
| eaglepartials.com | AVAILABLE |
| eagledirectloads.com | AVAILABLE |
| eaglefreightboard.com, eaglehotshotfreight.com, eagleflatbedloads.com, eaglepartialloads.com, eaglepartialflatbed.com, eaglehotshotdirect.com, eagledeckloads.com, eagleloadlist.com, eagleshipdirect.com, useeagleloads.com, flyeagleloads.com, eaglegooseneck.com | AVAILABLE |
| eagleflatbed.com, eagleloads.com | TAKEN |

## 3. Costs (pricing checked Dec 2, 2026)
| Item | Choice | Day 1 | Monthly |
|---|---|---|---|
| Domain | Cloudflare Registrar .com, at cost; needs Cloudflare nameservers (free DNS) | $11.17/yr | ~$0.93 amortized |
| Alt. domain | Porkbun .com | $11.81/yr | |
| Hosting | Render Hobby workspace ($0) + Starter web service (0.5 CPU / 512 MB) | prorated | $7.00 |
| Disk | Render persistent disk, 1 GB at $0.25/GB for SQLite + uploads | | $0.25 |
| TLS / custom domain | Render, 2 custom domains included on Hobby, automatic TLS | $0 | $0 |
| Email | Resend Free: 3,000/mo, 100/day cap, 1+ domain | $0 | $0 |
| Email (later) | Resend Pro: 50,000/mo, no daily cap, $0.90 per extra 1k | | $20 |
| SMS (optional, skip at launch) | Twilio: local number $1.15/mo, $0.0083/segment + carrier fee $0.0035–0.005; A2P 10DLC brand $4.50 + campaign vetting $15 one-time, Low-Volume Mixed campaign $1.50/mo | $19.50 + per msg | $2.65 + ~$0.012–0.013/SMS |
| **Total, email-only launch** | | **~$18.42** (domain + first month) | **$7.25 hosting (~$8.18 incl. domain)** |

Notes:
- Render Free compute can't attach a disk and sleeps when idle, so it's not usable for SQLite.
- Render deploys from a Git repo. A private GitHub repo is free.
- Sources: render.com/pricing, resend.com/pricing, twilio.com/en-us/sms/pricing/us, help.twilio.com (A2P 10DLC fees), porkbun.com/products/domains, and Cloudflare at-cost $11.17 (domainoffer.net / nextname.app, Dec 2026; Cloudflare's own price page blocks fetches).

## 4. Deploy steps (after approval)
1. Register the domain. Point DNS at Render: CNAME `www` to `<service>.onrender.com`, and the apex per Render's custom-domain instructions.
2. Push this folder to a private GitHub repo and create the Render Blueprint from `render.yaml`.
   - Set `PUBLIC_BASE_URL=https://<domain>`, `ADMIN_EMAIL` and `ADMIN_PASSWORD`.
   - `SESSION_SECRET` is generated automatically.
3. Check that `https://<domain>/healthz` returns `{"status":"ok","board_mode":"listing_only","db":"ok"}`.
4. Optional real email: verify the domain in Resend (SPF/DKIM DNS records), then set `EAGLE_EMAIL_PROVIDER=resend`, `RESEND_API_KEY` and `EMAIL_FROM`. Until then, mail only goes to the outbox log.
