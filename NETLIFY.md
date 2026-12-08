# Netlify front door (app stays on Fly.io)

Netlify serves the public address and proxies every request to the Fly app (`netlify.toml`).
Sessions, 2FA, security headers and the gated JS files work unchanged.

## Steps
1. Netlify → Add new site → Import from GitHub → `Vgroup2023/CATAIR-FTZ`, branch `main`.
   Build command: none. Publish directory: `netlify-site` (already set in `netlify.toml`).
2. Note the site address (e.g. `your-site.netlify.app`, or your custom domain).
3. On your Mac, in the repo folder, tell the app its public hostname (no `https://`):
   `fly secrets set FTZ_PUBLIC_HOST=your-site.netlify.app`
   then `fly deploy` (this release adds the setting). Without it, sign-in is refused as a cross-site request.
4. Open the Netlify address and sign in.

## Notes
- Keep the Fly app running: it is the server. Netlify only forwards traffic.
- Rate limiting sees Netlify's address, not each visitor's. Limits are shared across visitors.
- Netlify proxies time out at ~26 s, so very large uploads or slow exports may fail there.
- Fly's own address keeps working; restrict it later if you want Netlify to be the only entry.
