# EDHPod – automatic daily posting

How posts get from `queue/` to Instagram, and the one-time setup to switch it on.

## How it works

```
daily 17:01    "Daily post" workflow
UTC            ├─ rebuild today's post from live Scryfall (fresh prices), render, alt text, compliance checks
               ├─ put slides on GitHub Pages (Instagram fetches images from a public URL)
               ├─ publish via the official Instagram API (no approval step)
               └─ Telegram: "✅ Published <link>"  or  "🚨 failed <log link>"

after each     "Generate posts" workflow
daily run      ├─ fewer than 7 days queued? → Claude writes posts until 14 are
               ├─ every post: Scryfall data → write → build gates → fact-check against oracle text
               └─ Telegram: "🆕 N new post(s) queued: …"  or  "🚨 Writing new posts failed …"

weekly         "Check Instagram token" workflow (alerts on Telegram if the token stopped working)
```

**Who starts the workflows:** cron-job.org starts "Daily post" (Part 6). GitHub's own schedule
stays in the workflow file only as a backup, because GitHub starts it hours late on this repo
(a 17:00 run has started at 00:18). A late run still publishes the post of its own day,
never tomorrow's. "Generate posts" starts by itself when a "Daily post" run finishes.

**What you do by hand:** nothing day to day. Read the post on Instagram when the Telegram message arrives. Two one-time steps the Instagram API can't do: pin the welcome post and paste the bio.

**Safety rules built in:**
- Posts are written only from Scryfall data and checked twice: by the build gates (cards exist, are Commander-legal, have current prices, the caption has the disclaimers, the text fits the slides) and by a separate fact-check against the oracle text. A post that still fails after two repairs is dropped, never published.
- A post with a `rejected.json` is never published.
- A post is never published twice.
- Every failure is reported on Telegram.

---

## One-time setup

Do the parts in this order. Each secret you create goes into the GitHub repo in Part 2, step 6.

### Part 1 — Telegram bot (5 minutes, phone)

1. In Telegram, search for **@BotFather** (it has a blue verified tick) and open the chat.
2. Send `/newbot`.
   - Name: `EDHPod Approvals`
   - Username: anything ending in `bot` that isn't taken, e.g. `edhpod_approvals_bot`
3. BotFather replies with a **token** like `7012345678:AAH…`. That's **`TELEGRAM_BOT_TOKEN`**. Keep it private; anyone who has it controls the bot.
4. Tap the `t.me/…` link in BotFather's reply to open your bot, and press **Start**.
5. Find your chat id. In the terminal on this machine:
   ```bash
   cd /work/u19d26/EDHPod
   python3 pipeline/telegram_bot.py whoami
   ```
   It asks for the token. Paste it and press Enter; nothing shows while you paste.
   It prints `chat id: 123456789`. That's **`TELEGRAM_CHAT_ID`**.

### Part 2 — GitHub (15 minutes, browser)

1. **Account.** Sign up at github.com if you don't have an account, and verify your email.
2. **Repository.** Click **+ → New repository**.
   - Name: `edhpod`
   - Visibility: **Public** (GitHub Pages is only free for public repos)
   - Leave "Add a README" unticked → **Create repository**
3. **Pages.** In the repo: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
4. **Access token**, used for pushing from this machine and for the weekly token refresh. Click your avatar → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
   - Name: `edhpod`. Expiration: the longest offered. Put the expiry date in your calendar.
   - Repository access: **Only select repositories → edhpod**
   - Repository permissions:
     - **Contents: Read and write**
     - **Secrets: Read and write**
     - **Workflows: Read and write**
   - **Generate token**, then copy it (`github_pat_…`). That's **`SECRETS_PAT`**, and also your password for `git push`.
5. **Push the code.** Tell Claude the repo URL; Claude makes the first commit. Then run this in the terminal yourself, so the token never passes through the chat:
   ```bash
   cd /work/u19d26/EDHPod
   git config credential.helper 'cache --timeout=3600'   # keeps the token in memory only, not on disk
   git push -u origin main
   ```
   When asked, **Username** is your GitHub username and **Password** is the `github_pat_…` token.
6. **Secrets.** In the repo: **Settings → Secrets and variables → Actions → New repository secret**. Create each of these:

   | Name | Value |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | from Part 1, step 3 |
   | `TELEGRAM_CHAT_ID` | from Part 1, step 5 |
   | `SECRETS_PAT` | from Part 2, step 4 (only needed for old Instagram-login tokens; harmless to set) |
   | `IG_ACCESS_TOKEN` | from Part 3 below |

   As soon as the two Telegram secrets exist, previews start arriving within about 15 minutes. You can approve posts before Instagram is connected.

### Part 3 — Instagram API token (30 minutes, browser)

Meta gives new apps only **"API setup with Unified login"** (since late October 2026). That setup needs three things: a free **business portfolio** containing @edhpod, a **system user** in it, and a token for that system user. Upside: that token **never expires**.

You need a Facebook account to log in. It doesn't appear anywhere on the channel.

**A. Business portfolio with @edhpod in it**
1. Go to **business.facebook.com** → **Create a business portfolio**. Name: `EDHPod`. Enter your name and email.
2. Open **Settings** (gear icon) → **Accounts → Instagram accounts → Add**, and log in as **@edhpod**.

**B. Connect the app to the portfolio**
3. In the portfolio settings: **Accounts → Apps → Add → Connect an app ID**. Paste the App ID from the developer dashboard; it's at the top of the app page, or under **App settings → Basic**.
   - If the developer dashboard's "API setup with Unified login" page shows a **Connect business portfolio** button instead, use that.

**C. System user and token**
4. In the portfolio settings: **Users → System users → Add**. Name: `edhpod-publisher`. Role: **Admin**.
5. With the system user selected, click **Assign assets**:
   - **Instagram accounts → edhpod →** full control (or at least content/publishing)
   - **Apps → EDHPod Publisher →** full control
6. Click **Generate token** (on the system user):
   - App: **EDHPod Publisher**
   - Expiration: **Never**
   - Permissions: **`instagram_basic`** and **`instagram_content_publish`**. Also tick `business_management` if it's offered.
   - Generate, then copy the token. It is shown only once.

   If the developer dashboard's **API setup with Unified login** page offers a wizard to *create a configuration with a system user access token*, that's the same thing. Use the same permissions there.

**D. Check and save**
7. In the terminal (tcsh is fine):
   ```
   /work/u19d26/miniforge3/envs/pygem3.9/bin/python3 pipeline/instagram.py whoami
   ```
   Paste the token at the prompt. Expect `@edhpod  user_id=…  type=unified login`.
8. Save it as the repo secret **`IG_ACCESS_TOKEN`**.

You don't need App Review or Business Verification to publish to your own account. Leave the app in development mode.

### Part 4 — Test without posting

1. Repo → **Actions → Daily post → Run workflow**.
   - Leave **dry run** ticked.
   - Tick **allow_unapproved**.
   - Enter the date of a queued post.
   - Click **Run workflow**.
2. A few minutes later Telegram says **🧪 Dry run OK**. That proves Instagram fetched the slides and accepted the post.
3. Run **Actions → Check Instagram token** once by hand. A green run means the weekly check works.

### Part 5 — Go live

1. Pick the launch date. Then run:
   ```bash
   cd /work/u19d26/EDHPod/pipeline
   python3 reschedule.py 2026-12-01 --apply
   git add -A ../queue && git commit -m "Launch dates" && git push
   ```
   This puts the welcome post first and the content posts on the following days. Approvals survive the move.
2. On launch day, paste the bio from `ACCOUNT-TEXT.md` into Instagram (the API can't edit the bio).
3. When Telegram says the welcome post is published: open it in Instagram → **⋯ → Pin to your profile**.

### Part 6 — External timer (cron-job.org, 10 minutes)

1. **GitHub token that can only start workflows.** Avatar → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
   - Name: `cron-job`. Expiration: the longest offered. Put the date in your calendar.
   - Repository access: **Only select repositories → edhpod**
   - Repository permissions: **Actions: Read and write**. Nothing else.
2. **Two cron jobs on cron-job.org**, both with method **POST** and these headers:

   | Header | Value |
   |---|---|
   | `Accept` | `application/vnd.github+json` |
   | `Authorization` | `Bearer github_pat_…` (the token from step 1) |
   | `X-GitHub-Api-Version` | `2022-11-28` (accepted until March 2028) |
   | `Content-Type` | `application/json` |
   | `User-Agent` | `edhpod-cron` |

   | Job | URL (`https://api.github.com/repos/kaufmannwerner94-byte/edhpod/actions/workflows/…`) | Schedule | Body |
   |---|---|---|---|
   | EDHPod Daily post | `…/daily-post.yml/dispatches` | daily 17:01 UTC | `{"ref":"main","inputs":{"dry_run":"false"}}` |

   **Never test-run the daily job**: it publishes today's post on the spot. (An "EDHPod Approvals" job from the old setup is no longer needed; delete it.)

---

## Day to day

- **New content** is written automatically by "Generate posts" (needs the `ANTHROPIC_API_KEY` secret). To write extra posts now: Actions → Generate posts → Run workflow → days. Posts written by hand into `queue/` and pushed work as before.
- **To stop a queued post:** `python3 pipeline/approve.py` shows the queue; reject one by giving its folder a `rejected.json` (any JSON), then commit and push, and close the gap with `python3 pipeline/reschedule.py <date> --apply`.
- **Tokens:** the `cron-job` GitHub token expires on the date in your calendar; renew it and paste the new one into both cron jobs. The Instagram token never expires; a weekly check alerts you on Telegram if Meta revokes it. The GitHub token (`github_pat_…`) does expire. Renew it before the date in your calendar; it's only needed for pushing from this machine.

## Files

| File | Purpose |
|---|---|
| `pipeline/generate.py` | Writes new posts with Claude when the queue runs low |
| `pipeline/telegram_bot.py` | Telegram notifications (the approval buttons are no longer used) |
| `pipeline/daily.py` | The daily job (`prepare` / `publish`) |
| `pipeline/instagram.py` | Instagram API client; `whoami`, `limit`, `refresh` |
| `pipeline/queuekit.py` | Post states: queued, approved, rejected, published |
| `pipeline/checks.py` | The automatable part of COMPLIANCE.md |
| `pipeline/alttext.py` | Alt text per slide |
| `pipeline/approve.py` | Queue overview and approval from the terminal |
| `pipeline/reschedule.py` | Move unpublished posts to new dates |
| `pipeline/build_welcome_post.py` | The pinned welcome / disclaimer post |
| `pipeline/test_publish.py`, `test_telegram.py` | Tests against fake Instagram and Telegram |
| `.github/workflows/` | `daily-post`, `generate-posts`, `refresh-token` (token check) |
