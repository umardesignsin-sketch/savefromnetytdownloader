# SaveFromNet

A public media downloader for content the user owns or may download. It detects
YouTube, Instagram, TikTok, Facebook, Pinterest, Reddit, Threads, and
Dailymotion links. The 27 media and transcript tool pages share one URL validator, extraction service,
result UI, and streamed download path. Eighteen working single-image tools, a
batch image converter, five media utilities, and 21 practical media guides have their own pages. Localized tool pages,
the guides hub, tool directory, supported-link reference, image-format guide, transcript API documentation and trust pages bring the
public canonical page count to 117. Pages never invent formats: an option is
shown only after a source extractor returns it.

Useful starting points: [supported public URL formats](https://savefromnet.fun/supported-links),
[YouTube Shorts on a phone](https://savefromnet.fun/guides/youtube-shorts-on-phone),
[YouTube MP3 on a phone](https://savefromnet.fun/guides/youtube-mp3-on-phone),
and the [working downloader directory](https://savefromnet.fun/tools).

## Architecture

```
Vercel CDN: static pages built by generate_static.py (tools, guides, localized
pages, trust pages, CSS, JS, sitemap) plus redirects and headers in vercel.json
       ↓ /api/*, /analytics, /developers, /healthz
Vercel Python Function (api/index.py): Flask over ASGI, Fluid compute
  yt-dlp and gallery-dl as `python -m`, ffmpeg from imageio-ffmpeg, Deno from the deno wheel
       ↓                                   ↓
Redis (Upstash, via Vercel Marketplace)    /tmp work directory, deleted after each response
per-IP limits, events, visitor counts,
Batch Pro passes, developer accounts
```

Instances share no memory or disk, so the function keeps no state of its own.
An analysis is an HMAC-signed token bound to the browser cookie
(`DOWNLOAD_SIGNING_KEY`). `POST /api/download` prepares the chosen format and
answers in one streamed response: JSON progress lines, a `done` line, then
exactly `size` file bytes (or a final `error` line). The page assembles the
bytes and saves them; Recent downloads lives in the browser's localStorage.
Nothing is kept on the server after the response ends.

The batch image tool uses the same Pillow-based conversion path as the
single-image tools. A batch contains at most five still images, each within
the image limit and 20 megapixels, under the batch limit (see Limits). The endpoint
returns a ZIP of the actual results (maximum 32 MB) directly to the browser;
neither source images nor the ZIP are stored. Batch requests are rate limited
per IP and per browser. A Batch Pro pass (see [docs/batch-pro-dodo.md](docs/batch-pro-dodo.md))
raises the batch to ten images.

The YouTube Thumbnail Downloader accepts only validated YouTube video IDs and
fetches JPGs from the fixed YouTube thumbnail host. The four upload-based media
utilities use ffmpeg for real GIF, MP3, video trim, and audio cut output.
Uploads are capped by the media limit; source duration, segment length,
output size, concurrency and processing time are bounded. Files are kept in a
temporary directory for each request and deleted after the result is read.
The image cropper and AVIF converter use the existing Pillow path and image
cap. These utilities are linked from the tools directory and sitemap.

Seven country tools target US, UK, Australian and EU visitors: US, UK and
Australian passport photo makers, and UK VAT, EU VAT, Australian GST and US
sales tax calculators. `regional_data.py` holds the official photo rules and
published tax rates with their sources; pages render them and the browser
scripts read the same values. The photo tools run entirely in the browser with
MediaPipe face and person models. They crop to the official size and head
height, lay out a 6 × 4 inch print sheet at 300 dpi, and check an original photo
for online applications without changing it, because the US and UK services
require unedited uploads. They never alter the face or background. Update the
tax rates in `regional_data.py` when a country changes them.

`generate_static.py` renders the Flask templates into `dist/`, which Vercel
serves from its CDN. The Flask routes remain usable locally. `extractors/detect.py`
normalizes allowlisted public URL shapes before any network request.
`extractors/service.py` analyzes real source formats, caches public metadata
for 90 seconds per instance, and signs format selections into a ten-minute
analysis token. `downloader.py` prepares the selected format in a subprocess
and streams it; it never passes a raw user URL or format string to a shell.
`binaries.py` finds ffmpeg and the JavaScript runtime. `tools.py` owns tool-page
content and metadata. `guides.py` owns the editorial guides, each linked to a
working downloader. `site_pages.py` owns the tools directory and trust copy;
`growth/seo-audit-2026-10-07.md` explains the reference URL mapping and why
overlapping MP3 landing pages were deferred. `db.py` counts privacy-minimal
aggregate events per day in Redis (`ev:<day>`, kept 120 days). `store.py` wraps
Redis (Upstash REST) and falls back to an in-process store for local work and
tests; features that need shared state (payments, the visitor dashboard) report
themselves unavailable on Vercel until Redis is connected.

## Programmatic tool content

`tools.py` is the registry for all 26 canonical media and transcript routes. Each tool
defines its supported content types, link guidance, format explanation, errors,
metadata, and FAQ. `TOOL_SECTIONS` adds distinct, task-specific guidance to
selected routes; `TOOL_SEO_LINKS` connects those sections to relevant working
tools and guides. The shared `templates/site.html` renders these records, so a
copy change does not require a new route or a duplicate page template. Keep
claims aligned with `extractors/detect.py`, `extractors/service.py`, and the
tool-specific filtering in `app.py`. Add a new indexable URL only when its
actual downloader behavior and search intent differ from an existing route.
The route, link, and editorial-content checks live in `tests/test_platform.py`.
`guides.py` now includes specific-link and troubleshooting pages with a real
tool form and contextual related guides. The tools directory links to the new
pages. Run `python growth/build_target_inventory.py` after changing public
routes to refresh the canonical URL inventory; the tests compare that inventory
with the generated sitemap.

`yt-dlp` handles public video/audio sources and the YouTube to Transcript page's public caption tracks. The transcript endpoint downloads only a selected caption track into a temporary directory, returns bounded timed cues, and deletes the temporary file; TXT, SRT and VTT exports are generated in the browser. It does not run speech recognition for videos without accessible captions. `gallery-dl` handles accessible
Instagram post/profile/story media, TikTok Stories, and Pinterest images/GIFs.
When Instagram sends gallery-dl to its login page, a post falls back to yt-dlp,
which can still read a public video post.
Threads is limited to public posts that expose a video in Open Graph metadata.
The service does not use account cookies or bypass DRM, paywalls, private posts,
or other access controls. Source-site changes or data-center blocking can make
some public URLs unavailable; the API returns a clear error in that case.

## YouTube proxy

YouTube asks data-center IPs, including Vercel's, to sign in, so analysis and
downloads fail with "requires sign-in" without help. Set the environment
variable `YOUTUBE_PROXY_URL` to a rotating residential proxy
(`http://user:pass@host:port`); `config.youtube_proxy_args` adds `--proxy` to every yt-dlp call for a YouTube
URL only. Media bytes use the proxy too, because YouTube binds stream URLs to
the IP that requested them, so proxy bandwidth grows with download volume.

```powershell
vercel env add YOUTUBE_PROXY_URL production
```

## Local development

Requires Python 3.12 and Node.js 22+ (for the JS tests). On Windows:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Open `http://127.0.0.1:5000`. Flask serves every page locally. ffmpeg and Deno
come from the pip packages when they are not on `PATH`. To render the static
site, run `python generate_static.py`. Run checks with
`python -m unittest discover -s tests -v` and `npm run test:js`.

## API

- `POST /api/analyze` with `{ "url": "...", "tool": "youtube-to-mp3" }` returns
  title, author, thumbnail, duration, real available formats, and an
  `analysis_id`. Analysis IDs expire after 10 minutes and belong to the
  requesting anonymous browser.
- `POST /api/transcript` with a direct public YouTube `url` and optional returned
  `language` code returns actual caption cues, track languages and video metadata.
  The request is rate limited and does not store a transcript download file.
- `POST /api/v1/youtube/transcript` is the versioned public developer route for
  the same caption extractor. See the [API documentation](https://savefromnet.fun/youtube-transcript-api)
  for a request example, response fields, and limitations. It currently has no
  API key or paid entitlement and is intended for low-volume use.
- `POST /api/v2/youtube/transcript` accepts the same JSON with a developer Bearer
  API key. The subscription plan is $5/month for 1,000 successful transcripts,
  with four attempts per minute and two concurrent extractions per account.
  `/developers` provides checkout, key rotation, account recovery, usage and
  billing management. Checkout requires a separate Dodo subscription product
  and webhook; see [billing setup](docs/transcript-api-billing.md).
- `POST /api/download` with `analysis_id`, a returned `format_id`, and the
  tool slug prepares that format and streams progress lines followed by the
  file (`X-SFN-Stream: 1`). The server rechecks ownership and the selected
  format.
- `GET /healthz` reports the extractor, ffmpeg, JavaScript runtime, store,
  signing key, proxy and limits.
- `GET /api/metrics` returns aggregate counters only when
  `ADMIN_METRICS_TOKEN` is configured and supplied as a Bearer token.

## Private visitor dashboard

`/analytics` is a private, password-protected dashboard. Sign in with username
`admin` and the environment variable `DASHBOARD_PASSWORD`. The dashboard and
`GET /api/analytics` are never cached or indexed. `VISITOR_HASH_KEY` is a
separate secret used to derive a rotating daily HMAC from the request IP
and browser type. Neither the raw IP nor a media URL is stored in visitor
analytics. A first-party `/api/visit` page signal and visible-tab heartbeat
provide approximate unique visitors today, page views, live visitors in the
last five minutes, and country counts. The numbers start at deployment and
reset at midnight UTC; visitor rows expire after about two days. The dashboard
includes a draggable globe and updates every 15 seconds.

## Limits and storage

`limits.py` holds every size and time limit; pages, browser checks and the
server all read it.

- Uploads: Vercel accepts request bodies up to 4.5 MB, so image, media and
  batch uploads are 4 MB each. On Vercel Pro with the large-body beta, set
  `SFN_MAX_REQUEST_MB=20` (and `VERCEL_SUPPORT_LARGE_REQUEST_BODY=1`) to raise
  them to 8, 16 and 19 MB.
- Downloads: a prepared file may be up to `SFN_MAX_DOWNLOAD_MB` (default 200 MB),
  which leaves room in /tmp for yt-dlp's separate video and audio parts.
- Time: the function may run for `SFN_FUNCTION_MAX_DURATION` seconds (300, the
  `maxDuration` in vercel.json); preparation stops at 60% of that so the file
  can still be sent.
- Rate limits, shared through Redis: eight analyses, two download starts, two
  uploads per tool and 30 analytics events per IP per minute. Flask also limits
  each browser, and one instance prepares at most two downloads at once.

## Vercel deployment

1. `vercel login`, then `vercel link` in this folder (framework: Other).
2. Add Redis: Vercel dashboard → Storage → Upstash for Redis, connected to the
   project, which sets `KV_REST_API_URL` and `KV_REST_API_TOKEN`.
3. Environment variables (Production): `DOWNLOAD_SIGNING_KEY` and
   `VISITOR_HASH_KEY` (long random strings), `YOUTUBE_PROXY_URL`,
   `DASHBOARD_PASSWORD`, and for payments `DODO_MODE`, `DODO_API_KEY`,
   `BATCH_PASS_ENABLED`, `DODO_BATCH_PRODUCT_ID`, `DODO_WEBHOOK_SECRET`,
   `DODO_TRANSCRIPT_PRODUCT_ID`, `DODO_TRANSCRIPT_WEBHOOK_SECRET`.
4. `vercel deploy --prod` (or `npm run deploy`). The build runs
   `generate_static.py`; the function installs `requirements.txt`.
5. Add `savefromnet.fun` and `www.savefromnet.fun` to the project and point
   DNS at Vercel. vercel.json redirects www to the apex.

The Dodo webhook URLs are unchanged: `/api/batch-pass/webhook` and
`/api/developer/webhook`. Passes and developer accounts created on the old
Cloudflare Durable Objects were not carried over.
